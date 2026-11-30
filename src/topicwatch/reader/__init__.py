"""Safe public HTTP reader; transport injection is for isolated tests only."""

from functools import partial
from urllib.parse import urljoin

import anyio
import httpcore
import httpx

from topicwatch.security.network import SafeTransport
from topicwatch.security.proxy import PublicProxyTransport
from topicwatch.security.urls import validate_public_url

from .extract import ReaderError, extract_document, normalize_text

__all__ = ['Reader', 'ReaderError', 'TransientReaderError', 'extract_document', 'normalize_text']

# Deliberately excludes generic 500 errors, authentication and content/schema failures.
RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 502, 503, 504})
TRANSIENT_MESSAGES = {f'http_{status}': f'returned HTTP {status}' for status in RETRYABLE_HTTP_STATUSES}
TRANSIENT_MESSAGES.update(timeout='request timed out', transport='network request failed')


def retry_after_seconds(value):
    """Accept only HTTP delta-seconds 0..5; ignore dates/oversized/untrusted hints."""
    if isinstance(value, str) and len(value) <= 2 and value.isascii() and value.isdecimal():
        seconds = int(value)
        if seconds <= 5:
            return seconds
    return None


class TransientReaderError(ReaderError):
    """One failed transport attempt; only Runtime may retry it."""

    def __init__(self, code, retry_after=None):
        if code not in TRANSIENT_MESSAGES:
            raise ValueError('Invalid transient reader error code')
        self.code = code
        self.retry_after = retry_after_seconds(retry_after)
        super().__init__('Source ' + TRANSIENT_MESSAGES[code])


class Reader:
    def __init__(self, *, allowed_domains=None, timeout=25.0, max_bytes=10 * 1024 * 1024,
                 max_pages=40, max_redirects=5, transport=None, proxy_url=""):
        self.allowed_domains = list(allowed_domains or [])
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_pages = max_pages
        self.max_redirects = max_redirects
        self._client = httpx.AsyncClient(
            transport=transport or (PublicProxyTransport(proxy_url) if proxy_url else SafeTransport()),
            timeout=timeout, follow_redirects=False,
            trust_env=False, headers={'User-Agent': 'TopicWatch/0.1', 'Accept-Encoding': 'identity'},
        )

    async def read(self, url: str) -> dict:
        original = validate_public_url(url, self.allowed_domains)
        current = original
        try:
            with anyio.fail_after(self.timeout):
                for hop in range(self.max_redirects + 1):
                    current = validate_public_url(current, self.allowed_domains)
                    async with self._client.stream('GET', current) as response:
                        if response.status_code in (301, 302, 303, 307, 308):
                            if hop == self.max_redirects:
                                raise ReaderError('Redirect limit exceeded')
                            location = response.headers.get('location')
                            if not location:
                                raise ReaderError('Redirect has no location')
                            current = validate_public_url(urljoin(current, location), self.allowed_domains)
                            continue
                        if response.status_code != 200:
                            if response.status_code in RETRYABLE_HTTP_STATUSES:
                                raise TransientReaderError(f'http_{response.status_code}',
                                                           response.headers.get('retry-after'))
                            raise ReaderError(f'Source returned HTTP {response.status_code}')
                        # Refuse unexpected compression instead of allowing a decompression bomb.
                        if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                            raise ReaderError('Unsupported content encoding; uncompressed response required')
                        length = response.headers.get('content-length')
                        if length:
                            try:
                                declared = int(length)
                            except ValueError:
                                raise ReaderError('Invalid content length') from None
                            if declared < 0 or declared > self.max_bytes:
                                raise ReaderError('Response byte limit exceeded')
                        content = bytearray()
                        # MockTransport responses may already be buffered. Real network streams use raw bytes.
                        if response.is_stream_consumed:
                            content.extend(response.content)
                        else:
                            async for chunk in response.aiter_raw():
                                if len(content) + len(chunk) > self.max_bytes:
                                    raise ReaderError('Response byte limit exceeded')
                                content.extend(chunk)
                        if len(content) > self.max_bytes:
                            raise ReaderError('Response byte limit exceeded')
                        return await anyio.to_thread.run_sync(partial(
                            extract_document, bytes(content), response.headers.get('content-type', ''),
                            original, final_url=current, max_pages=self.max_pages,
                        ), abandon_on_cancel=True)
        except (TimeoutError, httpx.TimeoutException, httpcore.TimeoutException):
            raise TransientReaderError('timeout') from None
        except (httpx.NetworkError, httpcore.NetworkError,
                httpx.RemoteProtocolError, httpcore.RemoteProtocolError):
            raise TransientReaderError('transport') from None
        except (httpx.HTTPError, httpcore.ProtocolError):
            raise ReaderError('Source network request failed') from None
        raise ReaderError('Redirect limit exceeded')

    async def aclose(self):
        await self._client.aclose()
