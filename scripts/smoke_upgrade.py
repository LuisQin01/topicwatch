"""Replay old fixture data in an isolated copy, never migrate the original."""

import argparse
import asyncio
import hashlib
import json

import shutil
import sqlite3
import tempfile
from pathlib import Path

from topicwatch.config import Settings
from topicwatch.runtime import Runtime
from topicwatch.schemas import validate_note
from topicwatch.store import Store


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("verification/upgrade-smoke.json"))
    args = parser.parse_args()
    source = args.source.resolve()
    with sqlite3.connect(f"file:{source / 'topicwatch.sqlite3'}?mode=ro", uri=True) as db:
        old_version = db.execute("PRAGMA user_version").fetchone()[0]
        modes = {row[0] for row in db.execute("SELECT json_extract(payload,'$.mode') FROM runs")}
        assert modes == {"fixture"}, "This smoke script only replays fixture data"
    scratch = Path.home() / ".hermes/cache/scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="topicwatch-upgrade-", dir=scratch)) / "data"
    shutil.copytree(source, work)
    with sqlite3.connect(f"file:{source / 'topicwatch.sqlite3'}?mode=ro", uri=True) as original:
        with sqlite3.connect(work / "topicwatch.sqlite3") as copy:
            original.backup(copy)
    old_files = {
        str(p.relative_to(work)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in (work / "sources").rglob("*") if p.is_file()
    }
    store = Store(work)
    with store.connection() as db:
        new_version = db.execute("PRAGMA user_version").fetchone()[0]
        members = db.execute("SELECT document_id,payload FROM topic_documents").fetchall()
        for row in members:
            membership = json.loads(row["payload"])
            version = json.loads(db.execute("SELECT payload FROM document_versions WHERE id=?",
                                            (membership["current_version_id"],)).fetchone()[0])
            validate_note(membership["note"], version)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=work))
    await runtime.start()
    results = []
    try:
        for topic in store.list_topics():
            run = await runtime.enqueue(topic["id"])
            await runtime.wait(run["id"])
            result = store.get_results(run["id"])
            assert result["status"] == "completed_with_warnings", result["stop_reason"]
            assert result["counters"]["new"] == 0, result["counters"]
            assert result["counters"]["updated"] == 0, result["counters"]
            assert result["counters"]["duplicate"] == 3, result["counters"]
            results.append({"id": run["id"], "counters": result["counters"]})
    finally:
        await runtime.close()
    assert all(hashlib.sha256((work / path).read_bytes()).hexdigest() == digest
               for path, digest in old_files.items()), "Historical source files changed"
    with store.connection() as db:
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        assert integrity == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("SELECT count(*) FROM topic_documents").fetchone()[0] == len(members)
    report = {"mode": "fixture", "source": str(source), "copy": str(work),
              "old_schema": old_version, "new_schema": new_version,
              "historical_source_files_unchanged": len(old_files),
              "validated_note_evidence": len(members), "integrity": integrity, "runs": results}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
