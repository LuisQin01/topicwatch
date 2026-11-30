import pytest

from topicwatch.config import Settings
from topicwatch.store import Store


def topic(store):
    return store.create_topic(
        {"title": "Synthetic research", "description": "Study synthetic research evidence."}
    )


def test_topics_snapshot_persistence_and_validation(tmp_path):
    settings = Settings(mode="fixture", data_dir=tmp_path)
    assert settings.mode == "fixture"
    store = Store(tmp_path)
    t = topic(store)
    run = store.create_run(t["id"], "fixture", "once")
    assert store.create_run(t["id"], "fixture", "once")["id"] == run["id"]
    store.update_topic(t["id"], {"title": "Revised topic"})
    assert Store(tmp_path).get_run(run["id"])["config_snapshot"]["title"] == t["title"]
    assert store.get_topic(t["id"])["revision"] == 2
    with pytest.raises(RuntimeError):
        store.create_run(t["id"], "fixture")
    with pytest.raises(ValueError):
        store.create_topic({"title": "../", "description": "short"})
    with pytest.raises(KeyError):
        store.get_topic("missing")
    assert run["budget"]["model_calls"] == 0
    assert run["counters"]["new"] == 0
    assert store.list_topics()[0]["id"] == t["id"]


class SyntheticProvider:
    """Explicit synthetic test material; no external requests."""

    def __init__(self):
        self.body = "This synthetic study compares reproducible evaluation methods."
        self.url = "https://example.org/study"
        self.closed = False

    async def search(self, query, limit, allowed_domains):
        return [{"url": self.url, "title": "Synthetic study", "snippet": "Synthetic fixture"}]

    async def read(self, url):
        return {
            "url": url,
            "final_url": url,
            "title": "Synthetic study",
            "body": self.body,
            "paragraphs": [{"id": "p001", "text": self.body}],
            "metadata": {},
            "limitations": [],
        }

    async def action(self, context):
        if not context["candidates"]:
            return {"tool": "search_sources", "arguments": {"query": "synthetic study", "limit": 2}}
        for candidate in context["candidates"]:
            if candidate["outcome"]:
                continue
            if candidate["read_status"] == "pending":
                return {"tool": "read_source", "arguments": {"candidate_id": candidate["id"]}}
            return {
                "tool": "propose_note",
                "arguments": {
                    "candidate_id": candidate["id"],
                    "decision": "include",
                    "reason": "Matches research methods",
                    "note": {
                        "decision": "include",
                        "reason": "Matches research methods",
                        "title": "Synthetic study",
                        "summary": [{"text": self.body, "evidence_ids": ["e1"]}],
                        "key_points": [{"text": self.body, "evidence_ids": ["e1"]}],
                        "evidence": [{"id": "e1", "paragraph_id": "p001", "quote": self.body}],
                        "limitations": [],
                        "tags": ["synthetic"],
                    },
                },
            }
        return {"tool": "finish_run", "arguments": {"reason": "All synthetic candidates evaluated"}}

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_real_archive_then_dedupe_alias_and_version(tmp_path):
    from topicwatch.runtime import Runtime

    store = Store(tmp_path)
    t = topic(store)
    provider = SyntheticProvider()
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), provider)
    await runtime.start()
    try:
        first = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert first["status"] == "completed"
        assert first["counters"]["new"] == 1
        docs = store.list_documents(t["id"])
        doc_id = docs[0]["id"]
        assert (tmp_path / "topics" / t["id"] / "notes" / f"{doc_id}.md").is_file()
        assert "p001" in (tmp_path / "topics" / t["id"] / "notes" / f"{doc_id}.md").read_text()
        second = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert second["counters"]["duplicate"] == 1
        assert second["counters"]["new"] == 0
        provider.url = "https://example.org/mirror"
        alias = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert alias["counters"]["duplicate"] == 1
        provider.body += " A second version adds synthetic uncertainty measurements."
        split = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert split["counters"]["new"] == 1
        assert split["counters"]["updated"] == 0
        original = store.get_document(doc_id, t["id"])
        assert len(original["versions"]) == 1
        assert original["aliases"] == ["https://example.org/study"]
        mirror_id = store.get_results(split["id"])["items"][0]["document_id"]
        provider.body += " A third version revises those measurements."
        update = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert update["counters"]["updated"] == 1
        detail = store.get_document(mirror_id, t["id"])
        assert len(detail["versions"]) == 2
        assert detail["aliases"] == ["https://example.org/mirror"]
        assert detail["evidence"][0]["quote"] == provider.body
        assert detail["last_read_at"]
        assert detail["author"] is None
        assert detail["published_date"] is None
        assert len(Store(tmp_path).list_documents(t["id"])) == 2
        events = store.list_events(first["id"])
        assert [e["seq"] for e in events] == sorted({e["seq"] for e in events})
        results = store.get_results(first["id"])
        assert results["counters"]["new"] == 1
        assert results["provider"] == "SyntheticProvider"
        assert results["model"] == "synthetic-fixture"
        assert results["items"][0]["summary"][0]["evidence_ids"] == ["e1"]
        assert "This synthetic study" in store.get_brief(first["id"])
        calls = [e for e in events if e["type"] == "call_finished"]
        assert len(calls) == 6
        assert all(e["payload"]["duration_seconds"] >= 0 for e in calls)
        assert "fixture" in store.get_brief(first["id"])
    finally:
        await runtime.close()
    assert provider.closed


@pytest.mark.asyncio
async def test_forged_evidence_becomes_needs_review_without_archive(tmp_path):
    from topicwatch.runtime import Runtime

    class ForgedProvider(SyntheticProvider):
        async def action(self, context):
            action = await super().action(context)
            if action["tool"] == "propose_note":
                action["arguments"]["note"]["evidence"][0]["quote"] = "Invented unsupported evidence"
            return action

    store = Store(tmp_path)
    t = topic(store)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), ForgedProvider())
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["status"] == "completed_with_warnings"
        assert run["counters"]["needs_review"] == 1
        assert store.list_documents(t["id"]) == []
        assert any(e["type"] == "guardrail_blocked" for e in store.list_events(run["id"]))
    finally:
        await runtime.close()
