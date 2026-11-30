"""Live Tavily and OpenAI-compatible JSON actions; no implicit retries.

Tavily schema verified against its official endpoint/search.md documentation:
POST https://api.tavily.com/search, Bearer API key, results[].content is a
search snippet (never a read document). Basic searches use one API credit.
"""

from urllib.parse import urlsplit

import anyio
import httpcore
import httpx

from topicwatch.reader import RETRYABLE_HTTP_STATUSES, TRANSIENT_MESSAGES, Reader, retry_after_seconds
from topicwatch.security.network import SafeTransport
from topicwatch.security.proxy import PublicProxyTransport
from topicwatch.security.urls import normalize_host, validate_public_url

from .protocol import redact, strict_json


class ProviderError(ValueError):
    """Sanitized upstream error. It never contains raw HTTP bodies or keys."""


class TransientProviderError(ProviderError):
    """One failed transport attempt; only Runtime may retry it."""

    def __init__(self, code, retry_after=None):
        if code not in TRANSIENT_MESSAGES:
            raise ValueError('Invalid transient provider error code')
        self.code = code
        self.retry_after = retry_after_seconds(retry_after)
        super().__init__('Provider ' + TRANSIENT_MESSAGES[code])


class LiveProvider:
    def __init__(self, settings, *, transport=None, reader=None):
        missing = [name for name in ('llm_base_url', 'llm_model', 'llm_api_key')
                   if not getattr(settings, name, '').strip()]
        if missing:
            raise ProviderError('Missing live configuration: ' + ', '.join(name.upper() for name in missing))
        if '?' in settings.llm_base_url or '#' in settings.llm_base_url:
            raise ProviderError('Model base URL must not contain query or fragment')
        base = validate_public_url(settings.llm_base_url)
        parts = urlsplit(base)
        if parts.scheme != 'https' or parts.query or parts.fragment:
            raise ProviderError('Model base URL must be public HTTPS without query or fragment')
        self._model_url = base.rstrip('/') + '/chat/completions'
        self._model = settings.llm_model
        self._llm_key = settings.llm_api_key
        self._search_key = settings.search_api_key
        self.timeout = getattr(settings, 'provider_timeout', 45.0)
        self.max_response_bytes = getattr(settings, 'max_api_response_bytes', 2 * 1024 * 1024)
        self.max_context_chars = getattr(settings, 'max_context_chars', 48000)
        proxy_url = getattr(settings, 'proxy_url', '')
        self._reader = reader or Reader(proxy_url=proxy_url)
        self._allowed_domains = []
        self._client = httpx.AsyncClient(
                                         transport=transport or (PublicProxyTransport(proxy_url)
                                                                 if proxy_url else SafeTransport()),
                                         trust_env=False,
                                         follow_redirects=False, timeout=self.timeout,
                                         headers={'Accept-Encoding': 'identity'})

    async def _post_json(self, url: str, key: str, payload: dict) -> dict:
        try:
            with anyio.fail_after(self.timeout):
                async with self._client.stream('POST', url, headers={'Authorization': f'Bearer {key}'},
                                               json=payload) as response:
                    if response.status_code != 200:
                        if response.status_code in RETRYABLE_HTTP_STATUSES:
                            raise TransientProviderError(f'http_{response.status_code}',
                                                         response.headers.get('retry-after'))
                        raise ProviderError(f'Provider returned HTTP {response.status_code}')
                    if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                        raise ProviderError('Provider response uses unsupported compression')
                    data = bytearray()
                    if response.is_stream_consumed:
                        data.extend(response.content)
                    else:
                        async for chunk in response.aiter_raw():
                            if len(data) + len(chunk) > self.max_response_bytes:
                                raise ProviderError('Provider response byte limit exceeded')
                            data.extend(chunk)
                    if len(data) > self.max_response_bytes:
                        raise ProviderError('Provider response byte limit exceeded')
                    try:
                        result = strict_json(data)
                    except (ValueError, UnicodeError, RecursionError):
                        raise ProviderError('Provider returned invalid JSON') from None
                    if not isinstance(result, dict):
                        raise ProviderError('Provider returned invalid JSON object')
                    return result
        except (TimeoutError, httpx.TimeoutException, httpcore.TimeoutException):
            raise TransientProviderError('timeout') from None
        except (httpx.NetworkError, httpcore.NetworkError,
                httpx.RemoteProtocolError, httpcore.RemoteProtocolError):
            raise TransientProviderError('transport') from None
        except (httpx.HTTPError, httpcore.ProtocolError):
            raise ProviderError('Provider network request failed') from None

    async def search(self, query: str, limit: int, allowed_domains: list[str]) -> list[dict]:
        if not self._search_key.strip():
            raise ProviderError('Missing live configuration: SEARCH_API_KEY')
        if not isinstance(query, str) or not query.strip() or len(query) > 2000:
            raise ProviderError('Invalid search query')
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ProviderError('Search limit must be between 1 and 20')
        self._allowed_domains = [normalize_host(domain) for domain in allowed_domains]
        self._reader.allowed_domains = self._allowed_domains.copy()
        secrets = (self._llm_key, self._search_key)
        query = redact(query, secrets)
        payload = {'query': query, 'max_results': limit, 'include_domains': self._allowed_domains,
                   'search_depth': 'basic', 'topic': 'general', 'auto_parameters': False,
                   'include_answer': False, 'include_raw_content': False, 'include_images': False}
        result = await self._post_json('https://api.tavily.com/search', self._search_key, payload)
        if not isinstance(result.get('results'), list):
            raise ProviderError('Search provider response is missing results')
        hits, seen = [], set()
        for item in result['results']:
            if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ('url', 'title', 'content')):
                raise ProviderError('Search provider returned malformed result')
            if any(secret in item['url'] for secret in secrets):
                continue
            try:
                url = validate_public_url(item['url'], self._allowed_domains)
            except ValueError:
                continue
            if url in seen:
                continue
            seen.add(url)
            hits.append({'url': url, 'title': redact(item['title'][:500], secrets),
                         'snippet': redact(item['content'][:2000], secrets)})
            if len(hits) == limit:
                break
        return hits

    async def read(self, url: str) -> dict:
        return await self._reader.read(validate_public_url(url, self._allowed_domains))

    async def action(self, context: dict) -> dict:
        from .protocol import SYSTEM_PROMPT, build_context, validate_action

        self._allowed_domains = [normalize_host(d) for d in context['topic'].get('allowed_domains', [])]
        self._reader.allowed_domains = self._allowed_domains.copy()
        try:
            serialized, truncated = build_context(context, self.max_context_chars,
                                                   (self._llm_key, self._search_key))
        except (ValueError, TypeError, KeyError):
            raise ProviderError('Invalid or oversized action context') from None
        payload = {'model': self._model, 'messages': [
            {'role': 'system', 'content': SYSTEM_PROMPT},
            {'role': 'user', 'content': serialized},
        ], 'response_format': {'type': 'json_object'}, 'stream': False, 'max_tokens': 4096}
        result = await self._post_json(self._model_url, self._llm_key, payload)
        try:
            choice = result['choices'][0]
            if not isinstance(choice, dict) or choice.get('finish_reason') not in (None, 'stop'):
                raise ValueError('Incomplete model action')
            content = choice['message']['content']
            action = validate_action(content, defer_note_validation=True)
        except (ValueError, TypeError, KeyError, IndexError, RecursionError):
            raise ProviderError('Invalid model action; no repair call performed') from None
        action = redact(action, (self._llm_key, self._search_key))
        if truncated and action['tool'] == 'propose_note' and action['arguments'].get('note'):
            limitations = action['arguments']['note'].setdefault('limitations', [])
            if isinstance(limitations, list):
                limitations.append('Partial reading: source context was truncated to the model context budget.')
        return action

    async def review_note(self, note: dict) -> dict:
        """Make one independent citation-support review of a validated note."""
        from .review import REVIEW_FIELDS, REVIEW_SYSTEM_PROMPT, build_review_context, validate_review

        secrets = (self._llm_key, self._search_key)
        try:
            serialized = build_review_context(note, secrets)
            if len(serialized) > self.max_context_chars:
                raise ValueError('Review context limit exceeded')
        except (ValueError, TypeError, KeyError, RecursionError):
            raise ProviderError('Invalid or oversized review context') from None
        payload = {'model': self._model, 'messages': [
            {'role': 'system', 'content': REVIEW_SYSTEM_PROMPT},
            {'role': 'user', 'content': serialized},
        ], 'response_format': {'type': 'json_object'}, 'stream': False, 'max_tokens': 8192}
        result = await self._post_json(self._model_url, self._llm_key, payload)
        try:
            choices = result['choices']
            if not isinstance(choices, list) or len(choices) != 1:
                raise ValueError('Ambiguous model review')
            choice = choices[0]
            if not isinstance(choice, dict) or choice.get('finish_reason') != 'stop':
                raise ValueError('Incomplete model review')
            content = choice['message']['content']
            if not isinstance(content, str) or len(content) > 128000:
                raise ValueError('Invalid model review content')
            reviewed = strict_json(content)
            if not isinstance(reviewed, dict) or set(reviewed) != REVIEW_FIELDS:
                raise ValueError('Invalid model review envelope')
            reviewed = validate_review(reviewed | {'model': self._model}, note)
            # Validate again after redaction: replacement can grow a short secret
            # beyond the reason limit, and normalized output must remain valid.
            return validate_review(redact(reviewed, secrets), note)
        except (ValueError, TypeError, KeyError, IndexError, RecursionError):
            raise ProviderError('Invalid model review; no repair call performed') from None

    async def aclose(self):
        await self._client.aclose()
        await self._reader.aclose()
