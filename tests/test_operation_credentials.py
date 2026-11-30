"""Operation-scoped credentials; all HTTP uses synthetic contract responses."""

import json

import httpx
import pytest

from topicwatch import cli
from topicwatch.config import Settings
from topicwatch.providers import live, sources
from topicwatch.store import Store


def setup_runtime(tmp_path):
    settings = Settings(data_dir=tmp_path, llm_base_url="https://models.example/v1",
                        llm_model="contract-model", llm_api_key="test-model-credential", search_api_key="")
    store = Store(tmp_path)
    topic = store.create_topic({"title": "Research", "description": "Study public research sources."})
    return settings, store, topic["id"]


def model_response(tool, arguments):
    return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
        "content": json.dumps({"tool": tool, "arguments": arguments})}}]})


@pytest.mark.parametrize("source", ["arxiv", "crossref", "rss"])
async def test_cli_execution_public_sources_needs_no_search_key(tmp_path, monkeypatch, source):
    settings, store, topic_id = setup_runtime(tmp_path)
    config = {"provider": source}
    if source == "rss":
        config["feed_urls"] = ["https://example.org/feed"]
    sources.set_source_config(store, topic_id, config)
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.host == "models.example":
            if len(requests) == 1:
                return model_response("search_sources", {"query": "research", "limit": 1})
            return model_response("finish_run", {"reason": "Contract completed"})
        assert "authorization" not in request.headers
        if source == "crossref":
            return httpx.Response(200, json={"message": {"items": []}})
        return httpx.Response(200, content=b'<feed xmlns="http://www.w3.org/2005/Atom"/>')

    monkeypatch.setattr(live, "SafeTransport", lambda: httpx.MockTransport(respond))
    monkeypatch.setattr(sources, "SafeTransport", lambda: httpx.MockTransport(respond))
    result, = await cli.execute(settings, store, topic_id)
    assert result["status"] == "completed", result["stop_reason"]
    assert result["budget"]["model_calls"] == 2
    assert result["budget"]["search_calls"] == 1
    assert len(requests) == 3
    assert all(request.url.host != "api.tavily.com" for request in requests)
    assert settings.search_api_key == ""


async def test_reused_provider_rechecks_tavily_before_any_paid_call(tmp_path, monkeypatch):
    from topicwatch.runtime import Runtime

    settings, store, topic_id = setup_runtime(tmp_path)
    sources.set_source_config(store, topic_id, {"provider": "arxiv"})
    requests = []

    def respond(request):
        requests.append(request)
        return model_response("finish_run", {"reason": "Contract completed"})

    monkeypatch.setattr(live, "SafeTransport", lambda: httpx.MockTransport(respond))
    runtime = Runtime(store, settings)
    await runtime.start()
    try:
        first = await runtime.wait((await runtime.enqueue(topic_id))["id"])
        assert first["status"] == "completed"
        provider = runtime.provider
        sources.set_source_config(store, topic_id, {"provider": "tavily"})
        second = await runtime.wait((await runtime.enqueue(topic_id))["id"])
        assert second["status"] == "failed"
        assert "SEARCH_API_KEY" in second["stop_reason"]
        assert second["budget"]["model_calls"] == second["budget"]["search_calls"] == 0
        assert len(requests) == 1
        assert runtime.provider is provider
        sources.set_source_config(store, topic_id, {"provider": "crossref"})
        third = await runtime.wait((await runtime.enqueue(topic_id))["id"])
        assert third["status"] == "completed"
        assert len(requests) == 2
    finally:
        await runtime.close()


@pytest.mark.parametrize("key", ["", "   "])
async def test_direct_tavily_search_rejects_missing_key_before_transport(tmp_path, key):
    settings, _, _ = setup_runtime(tmp_path)
    settings.search_api_key = key
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"results": []})

    provider = live.LiveProvider(settings, transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(live.ProviderError, match="SEARCH_API_KEY"):
            await provider.search("research", 1, [])
        assert not requests
    finally:
        await provider.aclose()


async def test_markdown_import_archives_with_review_without_search_key(tmp_path, monkeypatch):
    from test_p1_imports import TEXT
    from test_semantic_provider import response, verdict

    from topicwatch.imports import ImportService
    from topicwatch.runtime import Runtime

    settings, store, topic_id = setup_runtime(tmp_path)
    service = ImportService(store, settings)
    prepared = service.prepare(topic_id, "notes.md", TEXT.encode(), "markdown")
    paragraph = prepared["paragraphs"][0]
    note = {"title": "Contract note", "decision": "include", "reason": "Relevant source",
            "summary": [{"text": paragraph["text"], "evidence_ids": ["e1"]}],
            "key_points": [{"text": paragraph["text"], "evidence_ids": ["e1"]}],
            "evidence": [{"id": "e1", "paragraph_id": paragraph["id"], "quote": paragraph["text"]}],
            "limitations": [], "tags": []}
    requests = []

    def respond(request):
        requests.append(request)
        assert request.url.host == "models.example"
        if len(requests) == 1:
            context = json.loads(json.loads(request.content)["messages"][1]["content"])
            return model_response("propose_note", {"candidate_id": context["candidates"][0]["id"],
                                  "decision": "include", "reason": "Relevant source", "note": note})
        if len(requests) == 2:
            return response(verdict())
        return model_response("finish_run", {"reason": "Contract completed"})

    monkeypatch.setattr(live, "SafeTransport", lambda: httpx.MockTransport(respond))
    runtime = Runtime(store, settings)
    await runtime.start()
    try:
        queued = await service.submit(topic_id, prepared["id"], runtime)
        result = await runtime.wait(queued["id"])
        assert result["search_source"]["provider"] == "tavily"
        assert result["status"] == "completed", result["stop_reason"]
        assert result["counters"]["new"] == 1
        assert result["budget"]["search_calls"] == result["budget"]["read_calls"] == 0
        assert result["budget"]["model_calls"] == len(requests) == 3
        assert len(store.list_documents(topic_id)) == 1
    finally:
        await runtime.close()


async def test_owned_cluster_provider_needs_only_model_credentials(tmp_path, monkeypatch):
    from test_p1_library_tools import archive

    from topicwatch.library_tools import LibraryTools

    settings, store, topic_id = setup_runtime(tmp_path)
    archive(store, topic_id, "https://example.org/a", "第一篇提供当前版本的正文引文。")
    archive(store, topic_id, "https://example.org/b", "第二篇提供当前版本的正文引文。")
    requests = []

    def respond(request):
        requests.append(request)
        assert request.url.host == "models.example"
        payload = json.loads(request.content)
        documents = json.loads(payload["messages"][1]["content"])["documents"]
        group = {"label": "Contract group", "relation": "related_topic", "reason": "Synthetic response",
                 "document_ids": [doc["id"] for doc in documents],
                 "evidence": [{"document_id": doc["id"], "version_id": doc["version_id"],
                               "quote": doc["evidence"][0]["quote"]} for doc in documents]}
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"groups": [group]})}}]})

    monkeypatch.setattr(live, "SafeTransport", lambda: httpx.MockTransport(respond))
    tools = LibraryTools(store, settings)
    result = await tools.cluster(topic_id)
    assert result["status"] == "completed", result["reason"]
    assert result["inference_provenance"] == "live"  # Real adapter, synthetic HTTP transport.
    assert result["model_calls"] == result["max_model_calls"] == len(requests) == 1
    assert len(result["groups"]) == 1
    assert LibraryTools(Store(tmp_path), settings).get_clusters(topic_id) == result


@pytest.mark.parametrize("field", ["llm_base_url", "llm_model", "llm_api_key"])
def test_model_credentials_stay_required_without_search(tmp_path, field):
    from topicwatch.config import ConfigurationError
    from topicwatch.providers import create_provider

    settings, _, _ = setup_runtime(tmp_path)
    setattr(settings, field, "   ")
    with pytest.raises(ConfigurationError, match=field.upper()):
        settings.validate_live()
    with pytest.raises(ValueError, match=field.upper()):
        create_provider(settings)
    with pytest.raises(live.ProviderError, match=field.upper()):
        live.LiveProvider(settings)


async def test_default_tavily_run_fails_before_model_or_search_charge(tmp_path, monkeypatch):
    settings, store, topic_id = setup_runtime(tmp_path)

    def forbidden_transport():
        pytest.fail("Missing Tavily credentials must fail before constructing the transport")

    monkeypatch.setattr(live, "SafeTransport", forbidden_transport)
    result, = await cli.execute(settings, store, topic_id)
    assert result["status"] == "failed"
    assert "SEARCH_API_KEY" in result["stop_reason"]
    assert result["budget"]["model_calls"] == result["budget"]["search_calls"] == 0
