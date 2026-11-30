"""DNS service failures must cross the same budgeted retry boundary."""

import time

import httpx
import pytest
from test_core import SyntheticProvider, topic
from test_providers_live import live_settings
from test_security_proxy import ProxyBackend

from topicwatch.config import Settings
from topicwatch.providers.live import LiveProvider, TransientProviderError
from topicwatch.reader import Reader, TransientReaderError
from topicwatch.runtime import Runtime
from topicwatch.security.proxy import PublicProxyTransport
from topicwatch.security.urls import UnsafeURL
from topicwatch.store import Store


@pytest.mark.parametrize('stage', ['read', 'search'])
@pytest.mark.parametrize('status', [408, 429, 502, 503, 504])
async def test_dns_transient_status_retries_with_persisted_budget(tmp_path, stage, status):
    calls = []

    def dns(request):
        calls.append(request)
        return httpx.Response(status, text='untrusted-response-secret')

    backend = ProxyBackend()
    transport = PublicProxyTransport('http://127.0.0.1:7897',
                                     doh_transport=httpx.MockTransport(dns), network_backend=backend)
    client = Reader(transport=transport) if stage == 'read' else LiveProvider(live_settings(), transport=transport)
    settings = Settings(mode='fixture', data_dir=tmp_path)
    store = Store(tmp_path)
    runtime = Runtime(store, settings, SyntheticProvider())
    run = store.create_run(topic(store)['id'], 'fixture')
    store.update_run(run['id'], status='running', budget=run['budget'] | {'limits': settings.budget_limits()})
    runtime._last_tick = time.monotonic()
    counter = 'read_calls' if stage == 'read' else 'search_calls'
    method = client.read if isinstance(client, Reader) else client.search
    args = ('https://example.org/article',) if stage == 'read' else ('research', 1, [])
    try:
        with pytest.raises((TransientReaderError, TransientProviderError)):
            await runtime._call(run['id'], counter, method, *args)
    finally:
        await client.aclose()
    assert len(calls) == store.get_run(run['id'])['budget'][counter] == 3
    events = store.list_events(run['id'])
    assert sum(e['type'] == 'call_retry' for e in events) == 2
    assert 'untrusted-response-secret' not in str(events)
    assert not backend.calls


@pytest.mark.parametrize('status,payload', [
    (403, None), (500, None), (200, {'Status': 2}),
    (200, {'Status': 0, 'Answer': [{'name': 'example.org.', 'type': 1, 'data': '10.0.0.1'}]}),
])
async def test_permanent_or_unsafe_dns_remains_permanently_rejected(status, payload):
    calls = []

    def dns(request):
        calls.append(request)
        return httpx.Response(status, json=payload)

    backend = ProxyBackend()
    reader = Reader(transport=PublicProxyTransport('http://127.0.0.1:7897',
                    doh_transport=httpx.MockTransport(dns), network_backend=backend))
    try:
        with pytest.raises(UnsafeURL):
            await reader.read('https://example.org/article')
    finally:
        await reader.aclose()
    assert len(calls) == 1
    assert not backend.calls
