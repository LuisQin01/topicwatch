import ssl

import anyio
import anyio.lowlevel
import httpcore
import httpx
import pytest


class ProxyStream:
    def __init__(self):
        self.writes = []
        self.sni = None
        self.closed = False
        self.reads = 0

    async def read(self, max_bytes, timeout=None):
        self.reads += 1
        if self.reads == 1:
            return b'HTTP/1.1 200 Connection established\r\n\r\n'
        return b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok'

    async def write(self, buffer, timeout=None):
        self.writes.append(buffer)

    async def start_tls(self, ssl_context, server_hostname, timeout=None):
        assert ssl_context.check_hostname
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED
        self.sni = server_hostname
        return self

    def get_extra_info(self, name):
        return None

    async def aclose(self):
        self.closed = True


class ProxyBackend(httpcore.AsyncNetworkBackend):
    def __init__(self):
        self.calls = []
        self.stream = ProxyStream()

    async def connect_tcp(self, host, port, **kwargs):
        self.calls.append((host, port))
        return self.stream


async def public_resolver(host, port):
    return ['93.184.216.34']


async def test_pins_connect_and_preserves_host_and_tls_identity():
    from topicwatch.security.proxy import PublicProxyTransport

    backend = ProxyBackend()
    transport = PublicProxyTransport('http://127.0.0.1:7897', resolver=public_resolver,
                                     network_backend=backend)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get('https://example.com/resource',
                                    extensions={'sni_hostname': 'attacker.test'},
                                    headers={'Host': 'attacker.test'})
        assert response.text == 'ok'
    assert backend.calls == [('127.0.0.1', 7897)]
    assert backend.stream.sni == 'example.com'
    wire = b''.join(backend.stream.writes)
    assert b'CONNECT 93.184.216.34:443 HTTP/1.1' in wire
    assert b'Host: example.com\r\n' in wire
    assert b'attacker.test' not in wire
    assert backend.stream.closed


@pytest.mark.parametrize('proxy', [
    None, 7897, b'http://127.0.0.1:7897', '', 'http://localhost:7897', 'https://127.0.0.1:7897',
    'http://127.0.0.2:7897', 'http://127.0.0.1', 'http://127.0.0.1:0',
    'http://127.0.0.1:65536', 'http://user:pass@127.0.0.1:7897',
    'http://127.0.0.1:7897/', 'http://127.0.0.1:7897?x',
    'http://127.0.0.1:7897#x', 'http://[::1]:7897',
])
def test_proxy_requires_explicit_exact_loopback_http_url(proxy):
    from topicwatch.security.proxy import PublicProxyTransport
    from topicwatch.security.urls import UnsafeURL

    with pytest.raises(UnsafeURL):
        PublicProxyTransport(proxy, resolver=public_resolver)


@pytest.mark.parametrize('answers', [[], ['127.0.0.1'], ['93.184.216.34', '10.0.0.1'],
                                     ['::ffff:127.0.0.1'], ['not-an-ip']])
async def test_rejects_every_private_mixed_or_empty_resolution_before_connect(answers):
    from topicwatch.security.proxy import PublicProxyTransport
    from topicwatch.security.urls import UnsafeURL

    async def resolve(host, port):
        return answers

    backend = ProxyBackend()
    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897', resolver=resolve, network_backend=backend,
    )) as client:
        with pytest.raises(UnsafeURL):
            await client.get('https://example.com')
    assert not backend.calls


@pytest.mark.parametrize('url', ['https://127.0.0.1', 'https://10.0.0.1',
                                  'https://localhost', 'https://user:pass@example.com'])
async def test_rejects_private_or_credentialed_url_without_dns(url):
    from topicwatch.security.proxy import PublicProxyTransport
    from topicwatch.security.urls import UnsafeURL

    async def forbidden(*args):
        pytest.fail('Must reject URL before resolution')

    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897', resolver=forbidden,
    )) as client:
        with pytest.raises(UnsafeURL):
            await client.get(url)


async def test_numeric_public_target_skips_dns():
    from topicwatch.security.proxy import PublicProxyTransport

    async def forbidden(*args):
        pytest.fail('Numeric IP must not require DNS')

    backend = ProxyBackend()
    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897', resolver=forbidden, network_backend=backend,
    )) as client:
        assert (await client.get('https://1.1.1.1')).status_code == 200
    assert backend.stream.sni == '1.1.1.1'


async def test_tls_uses_verified_httpx_ca_bundle_without_environment_override(monkeypatch):
    from topicwatch.security.proxy import PublicProxyTransport

    expected_roots = set(httpx.create_ssl_context(trust_env=False).get_ca_certs(binary_form=True))
    monkeypatch.setenv('SSL_CERT_FILE', __file__)
    monkeypatch.setenv('HTTPS_PROXY', 'http://attacker.invalid:8080')
    monkeypatch.setenv('ALL_PROXY', 'http://attacker.invalid:8080')

    class CheckingStream(ProxyStream):
        async def start_tls(self, ssl_context, server_hostname, timeout=None):
            assert set(ssl_context.get_ca_certs(binary_form=True)) == expected_roots
            return await super().start_tls(ssl_context, server_hostname, timeout)

    backend = ProxyBackend()
    backend.stream = CheckingStream()
    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897', resolver=public_resolver, network_backend=backend,
    ), trust_env=False) as client:
        await client.get('https://example.com')
    assert backend.calls == [('127.0.0.1', 7897)]


async def test_ipv6_connect_authority_is_bracketed():
    from topicwatch.security.proxy import PublicProxyTransport

    backend = ProxyBackend()
    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897', resolver=public_resolver, network_backend=backend,
    )) as client:
        await client.get('https://[2606:4700:4700::1111]:8443/a')
    assert b'CONNECT [2606:4700:4700::1111]:8443 HTTP/1.1' in backend.stream.writes[0]
    assert backend.stream.sni == '2606:4700:4700::1111'


async def test_transport_close_closes_unconsumed_response_and_rejects_reuse():
    from topicwatch.security.proxy import PublicProxyTransport

    backend = ProxyBackend()
    transport = PublicProxyTransport('http://127.0.0.1:7897', resolver=public_resolver,
                                     network_backend=backend)
    response = await transport.handle_async_request(httpx.Request('GET', 'https://example.com'))
    assert not backend.stream.closed
    await transport.aclose()
    assert backend.stream.closed
    await response.aclose()
    await transport.aclose()
    with pytest.raises(RuntimeError, match='closed'):
        await transport.handle_async_request(httpx.Request('GET', 'https://example.com'))


class ClosingDNS(httpx.MockTransport):
    def __init__(self, handler):
        super().__init__(handler)
        self.closed = False

    async def aclose(self):
        await anyio.lowlevel.checkpoint()  # Closure must survive an enclosing cancelled scope.
        self.closed = True


async def test_transport_close_is_shielded_from_cancellation():
    from topicwatch.security.proxy import PublicProxyTransport

    dns = ClosingDNS(lambda request: httpx.Response(200))
    transport = PublicProxyTransport('http://127.0.0.1:7897', doh_transport=dns)
    with anyio.CancelScope() as scope:
        scope.cancel()
        await transport.aclose()
    assert dns.closed


async def test_resolution_has_total_deadline_and_closes_dns_client():
    from topicwatch.security.proxy import PublicProxyTransport

    async def stall(request):
        await anyio.sleep_forever()

    dns = ClosingDNS(stall)
    backend = ProxyBackend()
    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897', doh_transport=dns, dns_timeout=0.01, network_backend=backend,
    )) as client:
        with pytest.raises(httpx.ConnectTimeout):
            await client.get('https://example.com')
    assert dns.closed
    assert not backend.calls


async def test_cancelled_connect_closes_proxy_socket():
    from topicwatch.security.proxy import PublicProxyTransport

    class WaitingStream(ProxyStream):
        async def read(self, max_bytes, timeout=None):
            await anyio.sleep_forever()

        async def aclose(self):
            await anyio.lowlevel.checkpoint()
            self.closed = True

    backend = ProxyBackend()
    backend.stream = WaitingStream()
    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897', resolver=public_resolver, network_backend=backend,
    )) as client:
        with anyio.move_on_after(0.02) as scope:
            await client.get('https://example.com')
        assert scope.cancel_called
        assert backend.stream.closed


def dns_response(record_type=1, address='93.184.216.34'):
    return {'Status': 0, 'TC': False, 'Answer': [
        {'name': 'example.com.', 'type': record_type, 'data': address},
    ]}


@pytest.mark.parametrize('timeout', [None, 0, -1, float('inf'), float('nan'), 31])
def test_dns_deadline_cannot_be_disabled_or_unbounded(timeout):
    from topicwatch.security.proxy import PublicProxyTransport

    with pytest.raises(ValueError):
        PublicProxyTransport('http://127.0.0.1:7897', dns_timeout=timeout)


async def test_compressed_dns_response_is_rejected_before_decompression():
    from topicwatch.security.proxy import PublicProxyTransport
    from topicwatch.security.urls import UnsafeURL

    class Unreadable(httpx.AsyncByteStream):
        async def __aiter__(self):
            pytest.fail('Compressed body must not be read')
            yield b''

    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897', doh_transport=httpx.MockTransport(lambda request: httpx.Response(
            200, headers={'Content-Encoding': 'gzip'}, stream=Unreadable(),
        )),
    )) as client:
        with pytest.raises(UnsafeURL):
            await client.get('https://example.com')


async def test_rebinding_is_rechecked_on_each_request():
    from topicwatch.security.proxy import PublicProxyTransport
    from topicwatch.security.urls import UnsafeURL

    resolutions = []

    async def rebind(host, port):
        resolutions.append(host)
        return ['93.184.216.34'] if len(resolutions) == 1 else ['10.0.0.1']

    backend = ProxyBackend()
    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897', resolver=rebind, network_backend=backend,
    )) as client:
        assert (await client.get('https://example.com')).status_code == 200
        with pytest.raises(UnsafeURL):
            await client.get('https://example.com/second')
    assert resolutions == ['example.com', 'example.com']
    assert len(backend.calls) == 1


@pytest.mark.parametrize('location', ['http://127.0.0.1/secret', 'https://private.example/secret'])
async def test_redirect_target_is_revalidated_before_connection(location):
    from topicwatch.security.proxy import PublicProxyTransport
    from topicwatch.security.urls import UnsafeURL

    class RedirectStream(ProxyStream):
        async def read(self, max_bytes, timeout=None):
            if self.reads == 0:
                return await super().read(max_bytes, timeout)
            return (b'HTTP/1.1 302 Found\r\nContent-Length: 0\r\nLocation: '
                    + location.encode() + b'\r\n\r\n')

    async def resolve(host, port):
        return ['93.184.216.34'] if host == 'example.com' else ['192.168.0.1']

    backend = ProxyBackend()
    backend.stream = RedirectStream()
    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897', resolver=resolve, network_backend=backend,
    ), follow_redirects=True) as client:
        with pytest.raises(UnsafeURL):
            await client.get('https://example.com')
    assert len(backend.calls) == 1
    assert backend.stream.closed


async def test_plain_http_uses_numeric_absolute_target_with_original_host():
    from topicwatch.security.proxy import PublicProxyTransport

    backend = ProxyBackend()
    backend.stream.reads = 1  # Plain HTTP has no CONNECT exchange.
    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897', resolver=public_resolver, network_backend=backend,
    )) as client:
        response = await client.post('http://example.com:8080/a?flag&x=%2f', content=b'payload')
    wire = b''.join(backend.stream.writes)
    assert b'POST http://93.184.216.34:8080/a?flag&x=%2f HTTP/1.1' in wire
    assert b'Host: example.com:8080' in wire
    assert b'payload' in wire
    assert backend.stream.sni is None
    assert response.text == 'ok'


async def test_private_aaaa_blocks_public_a_and_cname_does_not_trigger_extra_queries():
    from topicwatch.security.proxy import PublicProxyTransport
    from topicwatch.security.urls import UnsafeURL

    queries = []

    def dns(request):
        kind = int(request.url.params['type'])
        queries.append(kind)
        payload = dns_response(kind, '93.184.216.34' if kind == 1 else '::1')
        payload['Answer'].insert(0, {'name': 'example.com.', 'type': 5, 'data': 'alias.example.'})
        return httpx.Response(200, json=payload)

    backend = ProxyBackend()
    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897', doh_transport=httpx.MockTransport(dns), network_backend=backend,
    )) as client:
        with pytest.raises(UnsafeURL):
            await client.get('https://example.com')
    assert queries == [1, 28]
    assert not backend.calls


async def test_doh_queries_fixed_service_for_both_families_without_target_credentials():
    from topicwatch.security.proxy import PublicProxyTransport

    queries = []

    def dns(request):
        queries.append(request)
        kind = int(request.url.params['type'])
        return httpx.Response(200, json=dns_response(
            kind, '93.184.216.34' if kind == 1 else '2606:4700:4700::1111',
        ))

    backend = ProxyBackend()
    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897', doh_transport=httpx.MockTransport(dns), network_backend=backend,
    )) as client:
        await client.get('https://example.com', headers={'Authorization': 'Bearer target-only',
                                                       'X-API-Key': 'target-only'})
    assert [q.url.params['type'] for q in queries] == ['1', '28']
    for query in queries:
        assert query.url.host == 'dns.google'
        assert query.url.path == '/resolve'
        assert query.url.params['name'] == 'example.com'
        assert 'authorization' not in query.headers
        assert 'x-api-key' not in query.headers
    wire = b''.join(backend.stream.writes)
    assert b'Authorization: Bearer target-only' in wire
    assert b'target-only' not in backend.stream.writes[0]


@pytest.mark.parametrize('payload', [
    {}, {'Status': 2}, {'Status': False}, {'Status': '0'},
    {'Status': 0, 'TC': True}, {'Status': 0, 'Answer': {}},
    {'Status': 0, 'Answer': [None]}, {'Status': 0, 'Answer': [{'type': '1', 'data': '1.1.1.1'}]},
    dns_response(16, '1.1.1.1'), dns_response(1, '::1'), dns_response(1, '127.0.0.1'),
    {'Status': 0, 'Answer': [*dns_response()['Answer'], *dns_response(1, '10.0.0.1')['Answer']]},
])
async def test_doh_fails_closed_on_errors_and_malformed_or_private_answers(payload):
    from topicwatch.security.proxy import PublicProxyTransport
    from topicwatch.security.urls import UnsafeURL

    backend = ProxyBackend()
    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897',
        doh_transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
        network_backend=backend,
    )) as client:
        with pytest.raises(UnsafeURL):
            await client.get('https://example.com')
    assert not backend.calls


@pytest.mark.parametrize('response', [
    httpx.Response(200, content=b'not json'),
    httpx.Response(200, content=b' ' * 65537),
    httpx.Response(302, headers={'Location': 'http://127.0.0.1'}),
    httpx.Response(500),
])
async def test_doh_rejects_invalid_oversized_or_non_success_response(response):
    from topicwatch.security.proxy import PublicProxyTransport
    from topicwatch.security.urls import UnsafeURL

    backend = ProxyBackend()
    async with httpx.AsyncClient(transport=PublicProxyTransport(
        'http://127.0.0.1:7897',
        doh_transport=httpx.MockTransport(lambda request: response), network_backend=backend,
    )) as client:
        with pytest.raises(UnsafeURL):
            await client.get('https://example.com')
    assert not backend.calls
