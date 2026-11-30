"""P1 boundaries at the existing production Runtime seam."""

from test_note_revision import prepared


async def test_source_snapshot_and_real_runtime_search_accounting(tmp_path, monkeypatch):
    from test_core import SyntheticProvider, topic

    from topicwatch.config import Settings
    from topicwatch.providers import sources
    from topicwatch.runtime import Runtime
    from topicwatch.store import Store

    store = Store(tmp_path)
    topic_id = topic(store)["id"]
    sources.set_source_config(store, topic_id, {"provider": "arxiv"})
    calls = []

    async def search(config, query, limit, allowed_domains, **kwargs):
        calls.append((config, limit, allowed_domains))
        return []

    monkeypatch.setattr(sources, "search_sources", search)
    runtime = Runtime(store, Settings(mode="live", data_dir=tmp_path), SyntheticProvider())
    await runtime.start()
    try:
        run = await runtime.enqueue(topic_id)
        sources.set_source_config(store, topic_id, {"provider": "crossref"})
        result = await runtime.wait(run["id"])
        assert calls and all(c[0]["provider"] == "arxiv" for c in calls)
        assert result["budget"]["search_calls"] == len(calls)
        assert result["search_source"]["provider"] == "arxiv"
    finally:
        await runtime.close()


async def test_import_run_cannot_expand_into_network_search(tmp_path):
    store, runtime, run_id, _ = await prepared(tmp_path)
    store.update_run(run_id, input_mode="import")
    before = store.get_run(run_id)["budget"]["search_calls"]
    result = await runtime._tool(run_id, "search_sources", {"query": "outside import", "limit": 1})
    assert result[0] == "import_scope"
    assert store.get_run(run_id)["budget"]["search_calls"] == before


async def test_uploaded_fixture_note_preserves_data_provenance():
    from topicwatch.providers.fixtures import FixtureProvider

    content = "A user-uploaded research note whose authenticity is not evaluated by the fixture provider."
    action = await FixtureProvider().action({
        "topic": {"title": "User materials"},
        "candidates": [{"id": "upload", "url": "https://imports.topicwatch.invalid/file",
                        "outcome": None, "read_status": "read", "document": {
                            "title": "uploaded.md", "metadata": {"user_uploaded": True}, "limitations": [],
                            "paragraphs": [{"id": "p001", "text": content}]}}],
    })
    note = action["arguments"]["note"]
    assert note["summary"][0]["text"] == content
    assert "合成资料" not in note["reason"]
    assert "合成示例" not in note["tags"]
    assert any("未运行模型" in value for value in note["limitations"])
