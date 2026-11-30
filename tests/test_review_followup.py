"""Second review: real storage identities and durable cancellation boundaries."""

import pytest
from test_core import SyntheticProvider
from test_storage_review import TEXT, archive, document, make_topic, prepare

from topicwatch.config import Settings
from topicwatch.runtime import Runtime
from topicwatch.store import Store


def test_old_copy_at_new_url_cannot_roll_back_latest_source(tmp_path):
    store = Store(tmp_path)
    topic = make_topic(store)
    _, first = archive(store, topic, document())
    _, latest = archive(store, topic, document(TEXT + " New findings."))
    outcome, copy = archive(store, topic, document(url="https://example.org/b"))
    assert outcome == "new"
    assert copy["document_id"] != first["document_id"]
    assert store.get_document(first["document_id"], topic["id"])["current_version_id"] == latest["version_id"]
    assert archive(Store(tmp_path), topic, document(url="https://example.org/b"))[0] == "duplicate"


@pytest.mark.parametrize("crash", [False, True])
def test_redirect_convergence_then_split_preserves_history_and_recovers(tmp_path, monkeypatch, crash):
    store = Store(tmp_path)
    topic = make_topic(store)
    a, b = "https://example.org/a", "https://example.org/b"
    _, original_a = archive(store, topic, document(url=a))
    _, original_b = archive(store, topic, document(TEXT + " B's independent findings.", b))
    redirected = document(url=b)
    redirected["final_url"] = a
    archive(store, topic, redirected)
    changed = document(TEXT + " B is independent again.", b)
    run, candidate, note = prepare(store, topic, changed)
    if crash:
        with monkeypatch.context() as patch:
            patch.setattr(store, "write_artifact", lambda *args: (_ for _ in ()).throw(OSError("Crash before exports")))
            with pytest.raises(OSError, match="Crash"):
                store.archive(run["id"], candidate["id"], note)
        store = Store(tmp_path)
        store.recover_intents()
    else:
        store.archive(run["id"], candidate["id"], note)
    store.update_run(run["id"], status="completed")
    assert archive(Store(tmp_path), topic, document(url=a))[0] == "duplicate"
    assert archive(Store(tmp_path), topic, changed)[0] == "duplicate"
    # Both original evidence snapshots survive identity changes.
    for original in (original_a, original_b):
        detail = store.get_document(original["document_id"], topic["id"])
        assert original["version_id"] in {v["id"] for v in detail["versions"]}
    assert store.get_document(original_a["document_id"], topic["id"])["current_version_id"] == original_a["version_id"]
    with store.connection() as db:
        assert not db.execute("SELECT 1 FROM archive_intents WHERE state='pending'").fetchone()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["queued", "running", "interrupted"])
@pytest.mark.parametrize("startup", [False, True])
async def test_durable_cancel_event_wins_without_stopping_status(tmp_path, status, startup):
    store = Store(tmp_path)
    topic = make_topic(store)
    run = store.create_run(topic["id"], "fixture")
    store.update_run(run["id"], status=status)
    store.event(run["id"], "cancel_requested")

    class UncalledProvider(SyntheticProvider):
        called = False

        async def action(self, context):
            self.called = True
            return {"tool": "finish_run", "arguments": {"reason": "Should not run"}}

    reopened = Store(tmp_path)
    provider = UncalledProvider()
    runtime = Runtime(reopened, Settings(mode="fixture", data_dir=tmp_path), provider)
    try:
        if startup:
            await runtime.start()
        else:
            await runtime._execute(run["id"])
        assert reopened.get_run(run["id"])["status"] == "cancelled"
        assert not provider.called
        assert not any(e["type"] == "call_started" for e in reopened.list_events(run["id"]))
        with pytest.raises(RuntimeError, match="Only interrupted"):
            if not startup:
                await runtime.start()
            await runtime.resume(run["id"])
        assert reopened.create_run(topic["id"], "fixture")["status"] == "queued"
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_startup_recovers_legacy_alias_collision_pending_intent(tmp_path, monkeypatch):
    store = Store(tmp_path)
    topic = make_topic(store)
    a, b = "https://example.org/a", "https://example.org/b"
    archive(store, topic, document(url=a))
    _, old_b = archive(store, topic, document(TEXT + " B's old content.", b))
    archive(store, topic, document(url=b))
    # Persist the old implementation's convergence: A still owns canonical A,
    # but both URL aliases point to B. No production code creates this now.
    with store.connection() as db:
        db.execute("UPDATE document_aliases SET document_id=? WHERE canonical_url=?", (old_b["document_id"], a))
    run, candidate, note = prepare(store, topic, document(TEXT + " B's new content.", b))
    with monkeypatch.context() as patch:
        patch.setattr(store, "write_artifact", lambda *args: (_ for _ in ()).throw(OSError("Interrupted export")))
        with pytest.raises(OSError, match="Interrupted"):
            store.archive(run["id"], candidate["id"], note)
    reopened = Store(tmp_path)
    runtime = Runtime(reopened, Settings(mode="fixture", data_dir=tmp_path), SyntheticProvider())
    await runtime.start()
    try:
        assert reopened.get_run(run["id"])["status"] == "interrupted"
        with reopened.connection() as db:
            assert not db.execute("SELECT 1 FROM archive_intents WHERE state='pending'").fetchone()
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert (await runtime.cancel(run["id"]))["status"] == "cancelled"
    finally:
        await runtime.close()
