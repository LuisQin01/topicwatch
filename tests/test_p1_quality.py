"""Link checks use a real archive and a synthetic HTTP transport."""

import httpcore
import httpx
import pytest
from test_core import SyntheticProvider, topic

from topicwatch.config import Settings
from topicwatch.runtime import Runtime
from topicwatch.store import Store


async def archived(tmp_path):
    store = Store(tmp_path)
    settings = Settings(mode="fixture", data_dir=tmp_path)
    t = topic(store)
    runtime = Runtime(store, settings, SyntheticProvider())
    await runtime.start()
    try:
        await runtime.wait((await runtime.enqueue(t["id"]))["id"])
    finally:
        await runtime.close()
    return store, settings, t["id"], store.list_documents(t["id"])[0]


async def test_link_status_is_persisted_without_changing_archive(tmp_path):
    from topicwatch.quality import QualityService

    store, settings, topic_id, doc = await archived(tmp_path)
    before = store.get_document(doc["id"], topic_id)
    quality = QualityService(store, settings, transport=httpx.MockTransport(lambda _: httpx.Response(404)))
    result = await quality.check_links(topic_id)
    assert result["checked"] == 1
    detail = QualityService(store, settings).describe(topic_id, doc["id"])
    assert detail["link"]["status"] == "unavailable"
    assert detail["link"]["http_status"] == 404
    assert detail["link"]["version_id"] == doc["current_version_id"]
    assert "link_unavailable" in detail["automatic_labels"]
    assert store.get_document(doc["id"], topic_id) == before


async def test_private_redirect_never_gets_a_request(tmp_path):
    from topicwatch.quality import QualityService

    store, settings, topic_id, doc = await archived(tmp_path)
    calls = []

    def respond(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/private"})

    result = await QualityService(store, settings, transport=httpx.MockTransport(respond)).check_links(topic_id)
    assert calls == [doc["canonical_url"]]
    assert result["items"][0]["status"] == "unknown"
    assert result["requests"] == 1


async def test_annotations_are_attributed_scoped_redacted_and_version_bound(tmp_path):
    from topicwatch.quality import QualityService

    store, settings, topic_id, doc = await archived(tmp_path)
    settings.llm_api_key = "synthetic-secret-for-annotation"
    quality = QualityService(store, settings)
    value = quality.annotate(topic_id, doc["id"], {
        "labels": ["primary_source"], "note": "Checked " + settings.llm_api_key,
    })
    assert value["annotation"]["attribution"] == "user"
    assert value["annotation"]["note"] == "Checked [REDACTED]"
    assert value["annotation"]["stale"] is False
    with pytest.raises(ValueError):
        quality.annotate(topic_id, doc["id"], {"labels": ["guaranteed_true"]})
    other = topic(store)
    with pytest.raises(KeyError):
        quality.annotate(other["id"], doc["id"], {"labels": []})
    provider = SyntheticProvider()
    provider.body += " A changed version with additional information."
    runtime = Runtime(store, settings, provider)
    await runtime.start()
    try:
        await runtime.wait((await runtime.enqueue(topic_id))["id"])
    finally:
        await runtime.close()
    assert quality.describe(topic_id, doc["id"])["annotation"]["stale"] is True


async def test_fixture_link_check_never_uses_external_network(tmp_path):
    from topicwatch.quality import QualityService

    store, settings, topic_id, _ = await archived(tmp_path)
    report = await QualityService(store, settings).check_links(topic_id)
    assert report["status"] == "not_run_fixture"
    assert report["checked"] == report["requests"] == 0


@pytest.mark.parametrize("status,category", [(200, "reachable"), (403, "restricted"),
                                             (410, "unavailable"), (503, "unknown")])
async def test_http_errors_do_not_imply_unreliable_content(tmp_path, status, category):
    from topicwatch.quality import QualityService

    store, settings, topic_id, _ = await archived(tmp_path)
    quality = QualityService(store, settings, transport=httpx.MockTransport(lambda _: httpx.Response(status)))
    report = await quality.check_links(topic_id)
    assert report["items"][0]["status"] == category
    assert report["requests"] == 1


@pytest.mark.parametrize('error', [httpcore.ConnectError, httpcore.ConnectTimeout,
                                 httpcore.ReadError, httpcore.ReadTimeout, httpcore.RemoteProtocolError])
async def test_safe_transport_failure_does_not_starve_following_sources(tmp_path, error):
    from test_security_network import RecordingStream

    from topicwatch.quality import QualityService
    from topicwatch.security.network import SafeTransport

    store, settings, topic_id, _ = await archived(tmp_path)
    provider = SyntheticProvider()
    provider.url = 'https://example.net/independent'
    provider.body = 'An independent synthetic study documents a separate reproducible experiment.'
    runtime = Runtime(store, settings, provider)
    await runtime.start()
    try:
        await runtime.wait((await runtime.enqueue(topic_id))['id'])
    finally:
        await runtime.close()
    assert len(store.list_documents(topic_id)) == 2

    class Backend:
        def __init__(self):
            self.calls = 0
            self.stream = RecordingStream()

        async def connect_tcp(self, host, port, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise error('sensitive-network-diagnostic')
            return self.stream

    backend = Backend()
    quality = QualityService(store, settings, transport=SafeTransport(network_backend=backend))
    report = await quality.check_links(topic_id)
    assert report['status'] == 'completed'
    assert report['checked'] == report['requests'] == backend.calls == 2
    assert report['remaining'] == 0
    assert [item['status'] for item in report['items']] == ['unknown', 'reachable']
    assert backend.stream.closed
    assert 'sensitive-network-diagnostic' not in str(quality.history(topic_id))
    for item in report['items']:
        assert quality.describe(topic_id, item['document_id'])['link']['checked_at'] == item['checked_at']
