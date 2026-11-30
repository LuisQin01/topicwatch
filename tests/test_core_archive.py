import json

import pytest
from test_core import SyntheticProvider, topic

from topicwatch.config import Settings
from topicwatch.runtime import Runtime
from topicwatch.store import Store


@pytest.mark.asyncio
async def test_archive_write_failure_recovers_intent_before_explicit_resume(tmp_path, monkeypatch):
    store = Store(tmp_path)
    t = topic(store)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), SyntheticProvider())
    original = store.write_artifact
    failed = False

    def fail_once(relative, text):
        nonlocal failed
        if "/notes/" in relative and not failed:
            failed = True
            raise OSError("Synthetic disk fault")
        return original(relative, text)

    monkeypatch.setattr(store, "write_artifact", fail_once)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["status"] == "interrupted"
        assert run["counters"]["new"] == 0
        assert store.list_documents(t["id"]) == []
    finally:
        await runtime.close()
    restarted = Runtime(Store(tmp_path), Settings(mode="fixture", data_dir=tmp_path), SyntheticProvider())
    await restarted.start()
    try:
        recovered = store.get_run(run["id"])
        assert recovered["status"] == "interrupted"
        assert recovered["counters"]["new"] == 1
        doc = store.list_documents(t["id"])[0]
        path = tmp_path / "topics" / t["id"] / "notes" / f"{doc['id']}.md"
        assert "Synthetic study" in path.read_text()
        await restarted.resume(run["id"])
        completed = await restarted.wait(run["id"])
        assert completed["status"] == "completed"
        assert completed["counters"]["new"] == 1
        assert completed["budget"]["read_calls"] == 1
        assert len(store.get_document(doc["id"], t["id"])["versions"]) == 1
        results = json.loads((tmp_path / "runs" / run["id"] / "results.json").read_text())
        assert results["counters"]["new"] == 1
        assert not list(tmp_path.rglob(".topicwatch-*"))
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_new_limit_allows_updates_without_creating_orphan_versions(tmp_path):
    class ManyProvider(SyntheticProvider):
        def __init__(self):
            super().__init__()
            self.urls = ["https://example.org/old"]
            self.suffix = "Initial synthetic body"

        async def search(self, query, limit, allowed_domains):
            return [{"url": url, "title": "Synthetic item"} for url in self.urls]

        async def read(self, url):
            document = await super().read(url)
            document["body"] = url + " " + self.suffix
            document["paragraphs"] = [{"id": "p001", "text": document["body"]}]
            return document

        async def action(self, context):
            for candidate in context["candidates"]:
                if not candidate["outcome"] and candidate["read_status"] == "read":
                    self.body = candidate["document"]["body"]
                    break
            return await super().action(context)

    store = Store(tmp_path)
    t = topic(store)
    store.update_topic(t["id"], {"max_new_items": 1})
    provider = ManyProvider()
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), provider)
    await runtime.start()
    try:
        await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        provider.urls = ["https://example.org/new1", "https://example.org/old", "https://example.org/new2"]
        provider.suffix = "Updated synthetic body"
        # Ask for enough hits to include both new candidates and the update.
        original = provider.action

        async def action(context):
            result = await original(context)
            if result["tool"] == "search_sources":
                result["arguments"]["limit"] = 3
            return result

        provider.action = action
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["counters"]["new"] == 1
        assert run["counters"]["updated"] == 1
        assert run["counters"]["needs_review"] == 1
        assert len(store.list_documents(t["id"])) == 2
        with store.connection() as db:
            versions = db.execute("SELECT payload FROM document_versions").fetchall()
        assert len(versions) == 3
        assert all((tmp_path / json.loads(row["payload"])["body_path"]).exists() for row in versions)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_cancel_interrupted_archive_does_not_commit_on_restart(tmp_path, monkeypatch):
    store = Store(tmp_path)
    t = topic(store)
    original = store.write_artifact

    def fail_note(relative, text):
        if "/notes/" in relative:
            raise OSError("Synthetic note write failure")
        return original(relative, text)

    monkeypatch.setattr(store, "write_artifact", fail_note)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), SyntheticProvider())
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["status"] == "interrupted"
        assert (await runtime.cancel(run["id"]))["status"] == "cancelled"
    finally:
        await runtime.close()
    restarted = Runtime(Store(tmp_path), Settings(mode="fixture", data_dir=tmp_path), SyntheticProvider())
    await restarted.start()
    try:
        assert store.get_run(run["id"])["counters"]["new"] == 0
        assert store.list_documents(t["id"]) == []
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_export_failure_preserves_commits_and_worker_can_resume(tmp_path, monkeypatch):
    store = Store(tmp_path)
    t = topic(store)
    original = store.write_artifact
    failed = False

    def fail_export(relative, text):
        nonlocal failed
        if relative.endswith("/results.json") and not failed:
            failed = True
            raise OSError("Synthetic export fault")
        original(relative, text)

    monkeypatch.setattr(store, "write_artifact", fail_export)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), SyntheticProvider())
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["status"] == "interrupted"
        assert run["counters"]["new"] == 1
        await runtime.resume(run["id"])
        completed = await runtime.wait(run["id"])
        assert completed["status"] == "completed"
        assert completed["budget"]["read_calls"] == 1
        assert (
            json.loads((tmp_path / "runs" / run["id"] / "results.json").read_text())["counters"]["new"] == 1
        )
    finally:
        await runtime.close()
