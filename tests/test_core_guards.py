import pytest
from test_core import SyntheticProvider, topic

from topicwatch.config import Settings
from topicwatch.runtime import Runtime
from topicwatch.store import Store


@pytest.mark.asyncio
async def test_unavailable_tools_and_no_progress_are_bounded(tmp_path):
    class HostileProvider(SyntheticProvider):
        async def action(self, context):
            return {"tool": "shell", "arguments": {"command": "untrusted arbitrary command"}}

    store = Store(tmp_path)
    t = topic(store)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), HostileProvider())
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["status"] == "completed_with_warnings"
        assert run["budget"]["model_calls"] == 3
        assert run["budget"]["no_progress"] == 3
        assert "progress" in run["stop_reason"]
        assert len([e for e in store.list_events(run["id"]) if e["type"] == "guardrail_blocked"]) == 3
        assert store.list_documents(t["id"]) == []
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["url", "final_url"])
async def test_reader_result_urls_rechecked_before_persisting(tmp_path, field):
    class UnsafeDocument(SyntheticProvider):
        async def read(self, url):
            document = await super().read(url)
            document[field] = "http://127.0.0.1/private"
            return document

    store = Store(tmp_path)
    t = topic(store)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), UnsafeDocument())
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["counters"]["failed"] == 1
        assert store.list_documents(t["id"]) == []
        assert store.list_candidates(run["id"])[0]["document"] is None
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_search_filters_invalid_urls_and_enforces_distinct_candidate_cap(tmp_path):
    class OverflowSearch(SyntheticProvider):
        async def search(self, query, limit, allowed_domains):
            return [{"url": "http://127.0.0.1/private", "title": "Blocked"}] + [
                {"url": f"https://example.org/{i}", "title": "Synthetic"} for i in range(10)
            ]

    store = Store(tmp_path)
    t = topic(store)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path, max_candidates=2), OverflowSearch())
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        candidates = store.list_candidates(run["id"])
        assert len(candidates) == 2
        assert all(c["url"].startswith("https://example.org/") for c in candidates)
        assert run["budget"]["search_calls"] == 1
        assert run["counters"]["new"] == 1
        assert run["counters"]["duplicate"] == 1
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_provider_errors_cannot_impersonate_configuration_diagnostics(tmp_path):
    class ErrorProvider(SyntheticProvider):
        async def action(self, context):
            raise ValueError("Missing live configuration: secret-synthetic-key")

    store = Store(tmp_path)
    t = topic(store)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), ErrorProvider())
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["status"] == "failed"
        assert "secret-synthetic-key" not in str(store.get_results(run["id"]))
        assert "secret-synthetic-key" not in str(store.list_events(run["id"]))
    finally:
        await runtime.close()
