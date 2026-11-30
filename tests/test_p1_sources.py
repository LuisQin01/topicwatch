"""Synthetic transport contracts; real public probes live under verification/."""
import importlib

import httpx
import pytest

from topicwatch.store import Store


def sources():
    try:
        return importlib.import_module('topicwatch.providers.sources')
    except ModuleNotFoundError:
        pytest.fail('P1 source configuration module is not implemented')


def test_source_config_is_persistent_and_topic_scoped(tmp_path):
    api = sources()
    store = Store(tmp_path)
    one = store.create_topic({'title': 'One', 'description': 'Study source configuration.'})['id']
    two = store.create_topic({'title': 'Two', 'description': 'Study another configuration.'})['id']
    assert api.get_source_config(store, one) == {'provider': 'tavily', 'feed_urls': []}
    config = {'provider': 'rss', 'feed_urls': ['https://example.org/feed.xml']}
    assert api.set_source_config(store, one, config) == config
    assert api.get_source_config(Store(tmp_path), one) == config
    assert api.get_source_config(store, two) == {'provider': 'tavily', 'feed_urls': []}
    with store.connection() as db:
        assert db.execute('SELECT topic_id FROM p1_sources').fetchone()[0] == one
    for operation in (lambda: api.get_source_config(store, 'missing'),
                      lambda: api.set_source_config(store, 'missing', config)):
        with pytest.raises(KeyError):
            operation()


@pytest.mark.parametrize('payload', [
    None, [], {}, {'provider': 'other'}, {'provider': []},
    {'provider': 'rss'}, {'provider': 'rss', 'feed_urls': 'https://example.org/feed'},
    {'provider': 'rss', 'feed_urls': ['https://example.org/f'] * 6},
    {'provider': 'rss', 'feed_urls': [None]},
    {'provider': 'rss', 'feed_urls': ['http://example.org/feed']},
    {'provider': 'rss', 'feed_urls': ['https://127.0.0.1/feed']},
    {'provider': 'rss', 'feed_urls': ['https://[::1]/feed']},
    {'provider': 'rss', 'feed_urls': ['https://host.internal/feed']},
    {'provider': 'rss', 'feed_urls': ['https://secret@example.org/feed']},
    {'provider': 'arxiv', 'extra': 'discarding this would hide an error'},
])
def test_invalid_configuration_does_not_replace_saved_value(tmp_path, payload):
    api = sources()
    store = Store(tmp_path)
    topic_id = store.create_topic({'title': 'Source', 'description': 'Validate source input.'})['id']
    saved = api.set_source_config(store, topic_id, {'provider': 'arxiv'})
    with pytest.raises(ValueError):
        api.set_source_config(store, topic_id, payload)
    assert api.get_source_config(store, topic_id) == saved


async def test_crossref_query_is_encoded_and_hits_are_scoped_deduplicated_bounded():
    api = sources()
    assert hasattr(api, 'search_sources'), 'P1 search adapter is missing'
    calls = []

    def respond(request):
        calls.append(request)
        assert request.url.host == 'api.crossref.org'
        assert request.url.path == '/works'
        assert request.url.params['query'] == 'robots & 中文 + learning'
        assert request.url.params['rows'] == '2'
        assert request.headers['accept-encoding'] == 'identity'
        return httpx.Response(200, json={'message': {'items': [
            {'URL': 'https://127.0.0.1/private', 'title': ['unsafe']},
            {'URL': 'https://elsewhere.org/a', 'title': ['out of scope']},
            {'URL': 'https://doi.org/10.1/a', 'title': ['Study'], 'abstract': '<jats:p>Abstract.</jats:p>'},
            {'URL': 'https://doi.org/10.1/a#duplicate', 'title': ['Duplicate']},
            {'URL': 'https://doi.org/10.1/b', 'title': ['B' * 600], 'abstract': 'C' * 3000},
            {'URL': 'https://doi.org/10.1/c', 'title': ['Over limit']},
        ]}})

    hits = await api.search_sources({'provider': 'crossref'}, 'robots & 中文 + learning', 2,
                                    ['doi.org'], transport=httpx.MockTransport(respond))
    assert len(calls) == 1
    assert hits[0] == {'url': 'https://doi.org/10.1/a', 'title': 'Study', 'snippet': 'Abstract.'}
    assert hits[1] == {'url': 'https://doi.org/10.1/b', 'title': 'B' * 500, 'snippet': 'C' * 2000}
    assert len(hits) == 2


@pytest.mark.parametrize('status', [408, 429, 502, 503, 504])
async def test_retryable_response_is_one_attempt_for_runtime(status):
    from topicwatch.providers.live import TransientProviderError
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(status, headers={'Retry-After': '2'}, text='private upstream details')

    with pytest.raises(TransientProviderError) as error:
        await sources().search_sources({'provider': 'crossref'}, 'robotics', 1, [],
                                       transport=httpx.MockTransport(respond))
    assert error.value.code == f'http_{status}'
    assert error.value.retry_after == 2
    assert len(calls) == 1
    assert 'private' not in str(error.value)


@pytest.mark.parametrize('response', [
    httpx.Response(302, headers={'Location': 'https://127.0.0.1/secret'}),
    httpx.Response(500, text='secret'),
    httpx.Response(200, headers={'Content-Encoding': 'br'}, content=b''),
    httpx.Response(200, headers={'Content-Length': str(2 * 1024 * 1024 + 1)}),
    httpx.Response(200, headers={'Content-Length': '-1'}),
    httpx.Response(200, headers={'Content-Length': 'unknown'}),
    httpx.Response(200, content=b'x' * (2 * 1024 * 1024 + 1)),
    httpx.Response(200, text='not json'),
    httpx.Response(200, json={'message': {'items': 'not a list'}}),
    httpx.Response(200, json={'message': {'items': [{'URL': 'https://example.org', 'title': None}]}}),
])
async def test_unsafe_or_malformed_response_is_permanent_and_not_followed(response):
    from topicwatch.providers.live import ProviderError, TransientProviderError
    calls = []

    def respond(request):
        calls.append(request)
        return response

    with pytest.raises(ProviderError) as error:
        await sources().search_sources({'provider': 'crossref'}, 'robotics', 1, [],
                                       transport=httpx.MockTransport(respond))
    assert not isinstance(error.value, TransientProviderError)
    assert len(calls) == 1
    assert 'secret' not in str(error.value)


@pytest.mark.parametrize('query,limit,domains', [('', 1, []), ('x' * 2001, 1, []),
    ('x', 0, []), ('x', 21, []), ('x', True, []), ('x', 1, ['https://example.org'])])
async def test_invalid_search_never_requests_network(query, limit, domains):
    def respond(request):
        pytest.fail('invalid input reached network')
    with pytest.raises(ValueError):
        await sources().search_sources({'provider': 'crossref'}, query, limit, domains,
                                       transport=httpx.MockTransport(respond))


async def test_tavily_must_still_use_original_provider():
    def respond(request):
        pytest.fail('Tavily must not be routed to the new sources adapter')
    with pytest.raises(ValueError):
        await sources().search_sources({'provider': 'tavily'}, 'robots', 1, [],
                                       transport=httpx.MockTransport(respond))


ATOM = b'''<feed xmlns="http://www.w3.org/2005/Atom"><entry>
  <id>http://arxiv.org/abs/2401.01234v2</id><title>Robot study</title>
  <summary>Abstract only.</summary>
  <link rel="related" href="https://doi.org/10.1/other"/>
  <link rel="alternate" type="text/html" href="http://arxiv.org/abs/2401.01234v2"/>
</entry></feed>'''


@pytest.mark.parametrize('query,encoded', [('robots & learning + 中文', 'all:robots & learning + 中文'),
                                         ('ti:"robot learning" AND cat:cs.RO', 'ti:"robot learning" AND cat:cs.RO')])
async def test_arxiv_uses_atom_and_preserves_query_and_paper_version(query, encoded):
    calls = []

    def respond(request):
        calls.append(request)
        assert request.url.host == 'export.arxiv.org'
        assert request.url.params['search_query'] == encoded
        assert request.url.params['max_results'] == '1'
        return httpx.Response(200, content=ATOM)

    hits = await sources().search_sources({'provider': 'arxiv'}, query, 1, ['arxiv.org'],
                                          transport=httpx.MockTransport(respond))
    assert hits == [{'url': 'https://arxiv.org/abs/2401.01234v2', 'title': 'Robot study',
                     'snippet': 'Abstract only.'}]
    assert len(calls) == 1


async def test_rss_rotates_one_feed_per_call_without_query_filter_or_config_mutation():
    config = {'provider': 'rss', 'feed_urls': ['https://rss.example.org/a?token=public',
                                             'https://rss.example.org/b']}
    calls = []

    def respond(request):
        calls.append(str(request.url))
        return httpx.Response(200, content=b'''<rss version="2.0"><channel><item>
          <title>Unrelated news</title><link>https://example.org/story</link>
          <description>&lt;p&gt;Subscription summary.&lt;/p&gt;</description>
        </item></channel></rss>''')

    for _ in range(3):
        hits = await sources().search_sources(config, 'robotics', 2, ['example.org'],
                                              transport=httpx.MockTransport(respond))
        assert hits == [{'url': 'https://example.org/story', 'title': 'Unrelated news',
                         'snippet': 'Subscription summary.'}]
    assert calls == [config['feed_urls'][0], config['feed_urls'][1], config['feed_urls'][0]]
    assert set(config) == {'provider', 'feed_urls'}


async def test_rss_accepts_atom_with_relative_links_and_ignores_content_src():
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, content=b'''<feed xmlns="http://www.w3.org/2005/Atom"
          xml:base="https://example.org/posts/"><entry><title>Atom</title>
          <link rel="self" href="/feed"/><link href="article"/>
          <content src="https://127.0.0.1/private"/><summary>Excerpt</summary>
          </entry></feed>''')

    hits = await sources().search_sources({'provider': 'rss', 'feed_urls': ['https://example.org/feed']},
                                          'query', 1, [], transport=httpx.MockTransport(respond))
    assert hits == [{'url': 'https://example.org/posts/article', 'title': 'Atom', 'snippet': 'Excerpt'}]
    assert len(calls) == 1


@pytest.mark.parametrize('content', [
    b'<!DOCTYPE rss SYSTEM "https://127.0.0.1/private"><rss><channel/></rss>',
    b'<!DOCTYPE rss [<!ENTITY x "secret">]><rss><channel><item><title>&x;</title></item></channel></rss>',
    '<!DOCTYPE rss [<!ENTITY x "secret">]><rss><channel/></rss>'.encode('utf-16'),
    b'<rss><broken>', b'<html><title>Not a feed</title></html>',
])
async def test_xml_dtd_entities_and_non_feeds_are_rejected(content):
    from topicwatch.providers.live import ProviderError
    with pytest.raises(ProviderError, match='XML|feed'):
        await sources().search_sources({'provider': 'rss', 'feed_urls': ['https://example.org/feed']},
                                        'query', 1, [],
                                        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=content)))


@pytest.mark.parametrize('exception,code', [
    (httpx.ConnectError('private transport detail'), 'transport'),
    (httpx.ReadTimeout('private timeout detail'), 'timeout'),
    (httpx.RemoteProtocolError('private protocol detail'), 'transport'),
    (TimeoutError('private total timeout'), 'timeout'),
])
async def test_network_failures_are_sanitized_transient_errors(exception, code):
    from topicwatch.providers.live import TransientProviderError
    calls = []

    def respond(request):
        calls.append(request)
        raise exception

    with pytest.raises(TransientProviderError) as error:
        await sources().search_sources({'provider': 'arxiv'}, 'robotics', 1, [],
                                       transport=httpx.MockTransport(respond))
    assert error.value.code == code
    assert 'private' not in str(error.value)
    assert len(calls) == 1


async def test_real_total_timeout_closes_transport(monkeypatch):
    import anyio

    from topicwatch.providers.live import TransientProviderError
    api = sources()
    monkeypatch.setattr(api, 'REQUEST_TIMEOUT', 0.01)
    closed = []

    class SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            await anyio.sleep(1)

        async def aclose(self):
            closed.append(True)

    with pytest.raises(TransientProviderError) as error:
        await api.search_sources({'provider': 'crossref'}, 'robotics', 1, [], transport=SlowTransport())
    assert error.value.code == 'timeout'
    assert closed == [True]


async def test_unsafe_dns_is_permanent_without_connecting():
    from topicwatch.providers.live import TransientProviderError
    from topicwatch.security.network import PinnedBackend, SafeTransport
    from topicwatch.security.urls import UnsafeURL

    async def resolver(host, port):
        return ['93.184.216.34', '127.0.0.1']

    class NoConnect:
        async def connect_tcp(self, **kwargs):
            pytest.fail('mixed private DNS answer must never connect')

    with pytest.raises(UnsafeURL) as error:
        await sources().search_sources({'provider': 'crossref'}, 'robotics', 1, [],
            transport=SafeTransport(network_backend=PinnedBackend(resolver=resolver, backend=NoConnect())))
    assert not isinstance(error.value, TransientProviderError)


async def test_stream_size_limit_stops_before_remaining_chunks_and_closes():
    from topicwatch.providers.live import ProviderError
    closed = []

    class LargeStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'x' * (2 * 1024 * 1024)
            yield b'x'
            pytest.fail('stream was consumed after crossing the limit')

        async def aclose(self):
            closed.append(True)

    with pytest.raises(ProviderError, match='byte limit'):
        await sources().search_sources({'provider': 'crossref'}, 'query', 1, [],
            transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=LargeStream())))
    assert closed == [True]
