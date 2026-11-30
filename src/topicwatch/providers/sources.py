"""Per-topic source configuration and bounded public discovery adapters.

Protocol references checked against official documentation:
- https://info.arxiv.org/help/api/user-manual.html
- https://www.crossref.org/documentation/retrieve-metadata/rest-api/
- https://www.rssboard.org/rss-specification
- https://www.rfc-editor.org/rfc/rfc4287

Each invocation sends at most one provider GET; redirects are rejected rather
than followed. Explicit proxy mode uses PublicProxyTransport's existing bounded
DoH resolution in addition to that GET. DNS/connection policy remains owned by
SafeTransport/PublicProxyTransport. Search metadata never supplies read evidence.
"""

import json
import re
from collections import OrderedDict
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import anyio
import httpcore
import httpx
from lxml import etree

from topicwatch.reader import RETRYABLE_HTTP_STATUSES
from topicwatch.security.network import SafeTransport
from topicwatch.security.proxy import PublicProxyTransport
from topicwatch.security.urls import normalize_host, validate_public_url

from .live import ProviderError, TransientProviderError
from .protocol import strict_json

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
REQUEST_TIMEOUT = 25.0


def _validate_config(payload):
    if not isinstance(payload, dict) or set(payload) - {'provider', 'feed_urls'}:
        raise ValueError('Invalid source configuration fields')
    provider = payload.get('provider')
    if not isinstance(provider, str) or provider not in {'tavily', 'rss', 'arxiv', 'crossref'}:
        raise ValueError('Unsupported source provider')
    feeds = payload.get('feed_urls', [])
    if not isinstance(feeds, list) or len(feeds) > 5:
        raise ValueError('feed_urls must be a list of at most five public HTTPS URLs')
    normalized = []
    for feed in feeds:
        url = validate_public_url(feed)
        if urlsplit(url).scheme != 'https':
            raise ValueError('Feed URLs must use public HTTPS')
        if url not in normalized:
            normalized.append(url)
    if provider == 'rss' and not normalized:
        raise ValueError('RSS requires at least one feed URL')
    return {'provider': provider, 'feed_urls': normalized}


def _source_table(db):
    db.execute('''CREATE TABLE IF NOT EXISTS p1_sources (
        topic_id TEXT PRIMARY KEY REFERENCES topics(id) ON DELETE CASCADE,
        payload TEXT NOT NULL
    )''')


def get_source_config(store, topic_id):
    """Read persisted configuration; existing topics default to Tavily."""
    store.get_topic(topic_id)
    with store.connection() as db:
        _source_table(db)
        row = db.execute('SELECT payload FROM p1_sources WHERE topic_id=?', (topic_id,)).fetchone()
    return json.loads(row['payload']) if row else {'provider': 'tavily', 'feed_urls': []}


def set_source_config(store, topic_id, payload):
    """Replace configuration belonging to an existing topic."""
    store.get_topic(topic_id)
    config = _validate_config(payload)
    with store.connection() as db:
        _source_table(db)
        db.execute('''INSERT INTO p1_sources(topic_id,payload) VALUES (?,?)
            ON CONFLICT(topic_id) DO UPDATE SET payload=excluded.payload''',
                   (topic_id, json.dumps(config, ensure_ascii=False)))
    return config


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def _text(value):
    parser = _PlainText()
    parser.feed(value)
    parser.close()
    return ' '.join(' '.join(parser.parts).split())


def _bounded_hits(items, limit, allowed_domains):
    hits, seen = [], set()
    for url, title, snippet in items:
        try:
            url = validate_public_url(url, allowed_domains)
        except ValueError:
            continue
        if url in seen:
            continue
        seen.add(url)
        hits.append({'url': url, 'title': _text(title)[:500], 'snippet': _text(snippet)[:2000]})
        if len(hits) == limit:
            break
    return hits


async def _fetch(url, params, *, proxy_url, transport):
    url = validate_public_url(url)
    with anyio.fail_after(REQUEST_TIMEOUT):
        async with httpx.AsyncClient(
            transport=transport or (PublicProxyTransport(proxy_url) if proxy_url else SafeTransport()),
            trust_env=False, follow_redirects=False, timeout=REQUEST_TIMEOUT,
            headers={'Accept-Encoding': 'identity', 'User-Agent': 'TopicWatch/0.1'},
        ) as client, client.stream('GET', url, params=params) as response:
            if response.status_code in RETRYABLE_HTTP_STATUSES:
                raise TransientProviderError(f'http_{response.status_code}',
                                             response.headers.get('retry-after'))
            if response.status_code != 200:
                raise ProviderError(f'Source provider returned HTTP {response.status_code}')
            if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                raise ProviderError('Source provider compression is forbidden')
            if 'content-length' in response.headers:
                try:
                    length = int(response.headers['content-length'])
                except ValueError:
                    raise ProviderError('Invalid source response content length') from None
                if not 0 <= length <= MAX_RESPONSE_BYTES:
                    raise ProviderError('Source response byte limit exceeded')
            content = bytearray()
            if response.is_stream_consumed:
                content.extend(response.content)
            else:
                async for chunk in response.aiter_raw():
                    if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise ProviderError('Source response byte limit exceeded')
                    content.extend(chunk)
            if len(content) > MAX_RESPONSE_BYTES:
                raise ProviderError('Source response byte limit exceeded')
            return bytes(content)


def _crossref_items(content):
    try:
        payload = strict_json(content)
        items = payload['message']['items']
        if not isinstance(items, list):
            raise TypeError
        result = []
        for item in items:
            url, titles, abstract = item['URL'], item.get('title', []), item.get('abstract', '')
            if (not isinstance(url, str) or not isinstance(titles, list)
                    or not all(isinstance(title, str) for title in titles) or not isinstance(abstract, str)):
                raise ValueError
            result.append((url, titles[0] if titles else '', abstract))
        return result
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ProviderError('Malformed Crossref response') from None


_ATOM = '{http://www.w3.org/2005/Atom}'
_FEED_CURSORS = OrderedDict()


def _next_feed(feeds):
    # Shared by identical feed lists in this process, reset after restart or
    # eviction. Advance before awaiting, including failed attempts. No snapshot mutation.
    key = tuple(feeds)
    index = _FEED_CURSORS.pop(key, 0)
    _FEED_CURSORS[key] = (index + 1) % len(feeds)
    if len(_FEED_CURSORS) > 128:
        _FEED_CURSORS.popitem(last=False)
    return feeds[index]


def _element_text(parent, tag):
    element = parent.find(tag)
    return ''.join(element.itertext()) if element is not None else ''


def _feed_items(content, feed_url, *, arxiv=False):
    parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True,
                             recover=False, huge_tree=False)
    try:
        root = etree.fromstring(content, parser=parser, base_url=feed_url)
    except (etree.XMLSyntaxError, ValueError):
        raise ProviderError('Malformed XML feed') from None
    if root.getroottree().docinfo.doctype:
        raise ProviderError('XML DTD and entities are forbidden')
    items = []
    if root.tag == _ATOM + 'feed':
        for entry in root.findall(_ATOM + 'entry'):
            link = next((link for link in entry.findall(_ATOM + 'link')
                         if link.get('rel', 'alternate') == 'alternate'
                         and link.get('type', 'text/html') in {'text/html', 'application/xhtml+xml'}), None)
            url = (urljoin(link.base or feed_url, link.get('href', '')) if link is not None
                   else _element_text(entry, _ATOM + 'id'))
            if arxiv and url.startswith('http://arxiv.org/abs/'):
                url = 'https://' + url[len('http://'):]
            items.append((url, _element_text(entry, _ATOM + 'title'),
                          _element_text(entry, _ATOM + 'summary')))
    elif root.tag == 'rss' and root.find('channel') is not None and not arxiv:
        for entry in root.findall('channel/item'):
            link = _element_text(entry, 'link')
            url = urljoin(entry.base or feed_url, link) if link else ''
            items.append((url, _element_text(entry, 'title'), _element_text(entry, 'description')))
    else:
        raise ProviderError('Unsupported XML feed format')
    return items


async def search_sources(config, query, limit, allowed_domains, *, proxy_url='', transport=None):
    """Discover snippets with exactly one provider request (no retry/redirect).

    RSS reads a fixed subscription stream: query does not filter entries. One
    feed is selected round-robin per invocation, including failed attempts.
    Discovery metadata is never a read document; Runtime must still read it.
    """
    config = _validate_config(config)
    if config['provider'] == 'tavily':
        raise ProviderError('Tavily search must use the existing provider')
    if not isinstance(query, str) or not query.strip() or len(query) > 2000:
        raise ProviderError('Invalid search query')
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ProviderError('Search limit must be between 1 and 20')
    if not isinstance(allowed_domains, list) or not all(isinstance(d, str) for d in allowed_domains):
        raise ProviderError('Invalid domain scope')
    domains = [normalize_host(domain) for domain in allowed_domains]
    provider = config['provider']
    if provider == 'crossref':
        url, params = 'https://api.crossref.org/works', {'query': query, 'rows': limit}
    elif provider == 'arxiv':
        search_query = query if re.search(r'\b(?:all|ti|au|abs|co|jr|cat|rn|id):', query) else 'all:' + query
        url, params = 'https://export.arxiv.org/api/query', {
            'search_query': search_query, 'start': 0, 'max_results': limit,
        }
    else:
        url, params = _next_feed(config['feed_urls']), None
    try:
        content = await _fetch(url, params, proxy_url=proxy_url, transport=transport)
    except (TimeoutError, httpx.TimeoutException, httpcore.TimeoutException):
        raise TransientProviderError('timeout') from None
    except (httpx.NetworkError, httpcore.NetworkError,
            httpx.RemoteProtocolError, httpcore.RemoteProtocolError):
        raise TransientProviderError('transport') from None
    except (httpx.HTTPError, httpcore.ProtocolError):
        raise ProviderError('Source provider network request failed') from None
    items = _crossref_items(content) if provider == 'crossref' else _feed_items(
        content, url, arxiv=provider == 'arxiv')
    return _bounded_hits(items, limit, domains)
