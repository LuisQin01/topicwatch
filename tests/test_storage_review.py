"""Storage regressions use real SQLite and explicitly synthetic source text."""

import json
import sqlite3
from copy import deepcopy
from pathlib import Path

import pytest

from topicwatch.schemas import validate_note
from topicwatch.store import Store

TEXT = "Synthetic evaluation methods are reproducible. Results include explicit limitations."


def make_topic(store):
    return store.create_topic({"title": "Storage review", "description": "Synthetic storage regression evidence."})


def document(body=TEXT, url="https://example.org/a"):
    return {
        "url": url,
        "final_url": url,
        "body": body,
        "paragraphs": [{"id": "p001", "text": body}],
        "metadata": {"extractor_version": "synthetic-v1"},
        "limitations": [],
    }


def prepare(store, topic, source):
    run = store.create_run(topic["id"], "fixture")
    store.update_run(run["id"], status="running")
    store.add_candidate(run["id"], {"url": source["url"]}, "synthetic", source["url"])
    candidate = store.list_candidates(run["id"])[0]
    store.update_candidate(run["id"], candidate["id"], document=source, read_status="read")
    paragraph = source["paragraphs"][-1]
    evidence = {"id": "e1", "paragraph_id": paragraph["id"], "quote": paragraph["text"]}
    if "page" in paragraph:
        evidence["page"] = paragraph["page"]
    claim = {"text": paragraph["text"], "evidence_ids": ["e1"]}
    note = validate_note({
        "decision": "include", "reason": "Synthetic evidence", "title": "Synthetic source",
        "summary": [claim], "key_points": [claim], "evidence": [evidence],
    }, source)
    return run, candidate, note


def archive(store, topic, source):
    run, candidate, note = prepare(store, topic, source)
    outcome = store.archive(run["id"], candidate["id"], note)
    store.update_run(run["id"], status="completed")
    return outcome, store.get_results(run["id"])["items"][0]


@pytest.mark.parametrize("change", ["paragraphs", "extractor", "page", "body"])
def test_normalized_content_has_immutable_extraction_snapshots(tmp_path, change):
    store = Store(tmp_path)
    first_topic, second_topic = make_topic(store), make_topic(store)
    source = document()
    _, first = archive(store, first_topic, source)
    original = store.get_document(first["document_id"], first_topic["id"])
    version = original["versions"][0]
    body_path = tmp_path / version["body_path"]
    metadata_path = body_path.parent / "metadata.json"
    original_files = (body_path.read_bytes(), metadata_path.read_bytes())
    changed = deepcopy(source)
    if change == "paragraphs":
        left, right = TEXT.split(" Results")
        changed["paragraphs"] = [{"id": "p001", "text": left}, {"id": "p002", "text": "Results" + right}]
    elif change == "extractor":
        changed["metadata"]["extractor_version"] = "synthetic-v2"
    elif change == "page":
        changed["paragraphs"][0]["page"] = 2
    else:
        changed["body"] = TEXT.replace(". Results", ".\n\nResults")
    _, second = archive(store, second_topic, changed)
    detail = Store(tmp_path).get_document(first["document_id"], second_topic["id"])
    assert second["version_id"] != first["version_id"]
    assert len(detail["versions"]) == 2
    assert len({v["content_hash"] for v in detail["versions"]}) == 1
    assert (body_path.read_bytes(), metadata_path.read_bytes()) == original_files
    chosen = next(v for v in detail["versions"] if v["id"] == second["version_id"])
    assert chosen["extractor_version"] == changed["metadata"]["extractor_version"]
    assert json.loads((tmp_path / Path(chosen["body_path"]).parent / "metadata.json").read_text()) == chosen
    validate_note(detail["note"], chosen)
    validate_note(original["note"], version)
    assert archive(store, second_topic, changed)[0] == "duplicate"


@pytest.mark.parametrize("extractor_known", [True, False])
def test_v1_migration_preserves_history_and_allows_distinct_snapshots(tmp_path, extractor_known):
    store = Store(tmp_path)
    topic = make_topic(store)
    source = document()
    if not extractor_known:
        source["metadata"] = {}
    _, first = archive(store, topic, source)
    with store.connection() as db:
        row = db.execute("SELECT payload FROM document_versions WHERE id=?", (first["version_id"],)).fetchone()
        legacy = json.loads(row["payload"])
        legacy.pop("snapshot_key")
        legacy.pop("normalization_version")
        legacy["extractor_version"] = "unicode-nfkc-whitespace-v1"
        db.execute("UPDATE document_versions SET payload=? WHERE id=?", (json.dumps(legacy), first["version_id"]))
    before = store.get_document(first["document_id"], topic["id"])
    with store.connection() as db:
        # Reconstruct the released v1 table, including its old uniqueness constraint.
        db.executescript("""
            ALTER TABLE document_versions RENAME TO current_versions;
            CREATE TABLE document_versions (
                id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id),
                content_hash TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(document_id,content_hash)
            );
            INSERT INTO document_versions SELECT id,document_id,content_hash,payload FROM current_versions;
            DROP TABLE current_versions;
            CREATE INDEX version_hash ON document_versions(content_hash);
            PRAGMA user_version=1;
        """)
        before_rows = [tuple(row) for row in db.execute("SELECT * FROM document_versions")]
    migrated = Store(tmp_path)
    assert migrated.get_document(first["document_id"], topic["id"]) == before
    assert archive(migrated, topic, source)[0] == "duplicate"
    changed = deepcopy(source)
    changed["paragraphs"][0]["id"] = "p002"
    outcome, second = archive(migrated, topic, changed)
    assert outcome == "updated"
    assert second["version_id"] != first["version_id"]
    with migrated.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert [tuple(row) for row in db.execute(
            "SELECT id,document_id,content_hash,payload FROM document_versions WHERE id=?", (first["version_id"],)
        )] == before_rows
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM documents WHERE id=?", (first["document_id"],))
    assert len(Store(tmp_path).get_document(first["document_id"], topic["id"])["versions"]) == 2


def test_future_database_version_is_rejected_without_modification(tmp_path):
    path = tmp_path / "topicwatch.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE future_only (value TEXT)")
        db.execute("INSERT INTO future_only VALUES ('preserve me')")
        db.execute("PRAGMA user_version=999")
    original = path.read_bytes()
    with pytest.raises(RuntimeError, match="[Ss]chema|[Vv]ersion"):
        Store(tmp_path)
    assert path.read_bytes() == original


@pytest.mark.parametrize("status,cancel_event", [
    ("stopping", False), ("cancelled", False), ("interrupted", True), ("running", True),
])
def test_cancelled_pending_intent_cannot_replace_committed_note(tmp_path, monkeypatch, status, cancel_event):
    store = Store(tmp_path)
    topic = make_topic(store)
    _, first = archive(store, topic, document())
    original = store.get_document(first["document_id"], topic["id"])
    note_path = tmp_path / "topics" / topic["id"] / "notes" / f"{first['document_id']}.md"
    previous_note = note_path.read_bytes()
    run, candidate, note = prepare(store, topic, document(TEXT + " A changed synthetic result."))
    write = store.write_artifact

    def crash_after_note(path, text):
        write(path, text)
        if "/notes/" in path:
            raise OSError("Synthetic crash after file write, before database commit")

    with monkeypatch.context() as patch:
        patch.setattr(store, "write_artifact", crash_after_note)
        with pytest.raises(OSError, match="Synthetic crash"):
            store.archive(run["id"], candidate["id"], note)
    if cancel_event:
        store.event(run["id"], "cancel_requested")
    store.update_run(run["id"], status=status)
    reopened = Store(tmp_path)
    reopened.recover_intents()
    assert reopened.get_run(run["id"])["counters"]["updated"] == 0
    assert reopened.get_document(first["document_id"], topic["id"])["note"] == original["note"]
    assert note_path.read_bytes() == previous_note
    with reopened.connection() as db:
        pending = db.execute("SELECT id,state FROM archive_intents WHERE run_id=?", (run["id"],)).fetchone()
        assert pending["state"] == "aborted"
    # Even a direct retry after status changes cannot revive an aborted intent.
    reopened.update_run(run["id"], status="running")
    reopened.commit_intent(pending["id"], recovery=True)
    assert reopened.get_run(run["id"])["counters"]["updated"] == 0
    assert note_path.read_bytes() == previous_note


def test_archive_refuses_durable_cancel_request_even_while_running(tmp_path):
    store = Store(tmp_path)
    topic = make_topic(store)
    run, candidate, note = prepare(store, topic, document())
    store.event(run["id"], "cancel_requested")
    with pytest.raises(RuntimeError, match="not accepting archives"):
        store.archive(run["id"], candidate["id"], note)
    assert not store.list_documents(topic["id"])
    with store.connection() as db:
        assert db.execute("SELECT count(*) FROM archive_intents").fetchone()[0] == 0


@pytest.mark.parametrize("changing", ["a", "b"])
def test_diverging_alias_splits_source_without_repeated_updates(tmp_path, changing):
    store = Store(tmp_path)
    topic = make_topic(store)
    a, b = "https://example.org/a", "https://example.org/b"
    changing_url = {"a": a, "b": b}[changing]
    unchanged_url = b if changing == "a" else a
    sequence = [document(url=a), document(url=b), document(TEXT + " Changed source.", changing_url),
                document(url=unchanged_url), document(TEXT + " Changed source.", changing_url)]
    outcomes, items = [], []
    for source in sequence:
        outcome, item = archive(Store(tmp_path), topic, source)
        outcomes.append(outcome)
        items.append(item)
    assert outcomes == ["new", "duplicate", "new", "duplicate", "duplicate"]
    assert items[0]["document_id"] == items[1]["document_id"] == items[3]["document_id"]
    assert items[2]["document_id"] == items[4]["document_id"] != items[0]["document_id"]
    original = store.get_document(items[0]["document_id"], topic["id"])
    changed = store.get_document(items[2]["document_id"], topic["id"])
    assert original["current_version_id"] == items[0]["version_id"]
    assert original["aliases"] == [unchanged_url]
    assert changed["aliases"] == [changing_url]
    assert original["canonical_url"] == unchanged_url
    assert changed["canonical_url"] == changing_url
    assert len(original["versions"]) == len(changed["versions"]) == 1
    # Once independent, URL identity continues to produce normal updates.
    assert archive(store, topic, document(TEXT + " Changed again.", changing_url))[0] == "updated"
    assert archive(store, topic, document(url=unchanged_url))[0] == "duplicate"
    with store.connection() as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("changing", ["a", "b", "new"])
def test_cancelled_split_does_not_move_aliases_or_poison_retry(tmp_path, monkeypatch, changing):
    store = Store(tmp_path)
    topic = make_topic(store)
    _, first = archive(store, topic, document())
    archive(store, topic, document(url="https://example.org/b"))
    original = store.get_document(first["document_id"], topic["id"])
    changed_source = document(TEXT + " A cancelled change.", "https://example.org/" + changing)
    run, candidate, note = prepare(store, topic, changed_source)

    def crash(path, text):
        raise OSError("Synthetic crash before exports")

    with monkeypatch.context() as patch:
        patch.setattr(store, "write_artifact", crash)
        with pytest.raises(OSError, match="Synthetic crash"):
            store.archive(run["id"], candidate["id"], note)
    store.event(run["id"], "cancel_requested")
    store.update_run(run["id"], status="cancelled")
    store = Store(tmp_path)
    store.recover_intents()
    assert store.get_document(first["document_id"], topic["id"]) == original
    changed_source["body"] += " Retried with newer text."
    changed_source["paragraphs"][0]["text"] = changed_source["body"]
    assert archive(store, topic, changed_source)[0] == "new"
    assert archive(store, topic, changed_source)[0] == "duplicate"
