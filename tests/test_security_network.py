import ssl

import httpx
import pytest


class RecordingStream:
    def __init__(self, peer='93.184.216.34'):
        self.peer = peer
        self.sni = None
        self.writes = []
        self.closed = False
        self.replied = False

    def get_extra_info(self, name):
        return (self.peer, 443) if name == 'server_addr' else None

    async def start_tls(self, ssl_context, server_hostname, timeout=None):
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert ssl_context.check_hostname
        self.sni = server_hostname
        return self

    async def write(self, buffer, timeout=None):
        self.writes.append(buffer)

    async def read(self, max_bytes, timeout=None):
        if self.replied:
            return b''
        self.replied = True
        return b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok'

    async def aclose(self):
        self.closed = True


class RecordingBackend:
    def __init__(self, peer='93.184.216.34'):
        self.calls = []
        self.stream = RecordingStream(peer)

    async def connect_tcp(self, host, port, **kwargs):
        self.calls.append((host, port))
        return self.stream


async def test_actual_connection_uses_validated_ip_with_original_tls_and_host():
    from topicwatch.security.network import PinnedBackend, SafeTransport

    resolutions = []

    async def rebinding_resolver(host, port):
        resolutions.append(host)
        return ['93.184.216.34'] if len(resolutions) == 1 else ['127.0.0.1']

    raw = RecordingBackend()
    backend = PinnedBackend(resolver=rebinding_resolver, backend=raw)
    async with httpx.AsyncClient(transport=SafeTransport(network_backend=backend)) as client:
        response = await client.get('https://example.com/resource')
        assert response.text == 'ok'
    assert resolutions == ['example.com']
    assert raw.calls == [('93.184.216.34', 443)]
    assert raw.stream.sni == 'example.com'
    assert b'Host: example.com' in b''.join(raw.stream.writes)


@pytest.mark.parametrize('answers', [[], ['127.0.0.1'], ['93.184.216.34', '10.0.0.1'], ['::ffff:127.0.0.1']])
async def test_dns_private_or_mixed_answers_never_connect(answers):
    from topicwatch.security.network import PinnedBackend

    async def resolve(host, port):
        return answers

    raw = RecordingBackend()
    backend = PinnedBackend(resolver=resolve, backend=raw)
    with pytest.raises(ValueError):
        await backend.connect_tcp('example.com', 443)
    assert raw.calls == []


async def test_mismatched_peer_is_closed_before_http_or_tls():
    from topicwatch.security.network import PinnedBackend

    async def resolve(host, port):
        return ['93.184.216.34']

    raw = RecordingBackend(peer='127.0.0.1')
    with pytest.raises(ValueError):
        await PinnedBackend(resolver=resolve, backend=raw).connect_tcp('example.com', 443)
    assert raw.stream.closed
    assert not raw.stream.writes
    assert raw.stream.sni is None
