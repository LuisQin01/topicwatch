"""Replay archived real notes through Runtime's live review gate; no fresh search.

Source SQLite connections are read-only. Planning and source reading are deterministic
replay adapters; ONLY citation reviews use the real model. This is not a live-search
benchmark or a human quality assessment. Each case persists its real outcome/budget.
"""

import argparse
import asyncio
import copy
import json
import sqlite3
from dataclasses import replace
from pathlib import Path

from topicwatch.config import Settings
from topicwatch.providers.live import LiveProvider
from topicwatch.runtime import Runtime
from topicwatch.schemas import validate_note
from topicwatch.store import Store


def load_notes(directory):
    db_path = directory.resolve() / "topicwatch.sqlite3"
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
        rows = db.execute("SELECT payload FROM topic_documents ORDER BY rowid").fetchall()
        for row in rows:
            member = json.loads(row[0])
            version = json.loads(db.execute("SELECT payload FROM document_versions WHERE id=?",
                                           (member["current_version_id"],)).fetchone()[0])
            document = {**version, "url": version["final_url"], "title": member["title"],
                        "body": (directory / version["body_path"]).read_text()}
            note = validate_note(member["note"], document)
            yield {"source_dir": str(directory), "document_id": member["document_id"],
                   "version_id": member["current_version_id"], "note": note, "document": document}


class ReplayProvider:
    def __init__(self, live, case):
        self.live = live
        self.case = case

    async def action(self, context):
        if not context["candidates"]:
            return {"tool": "search_sources", "arguments": {"query": "archived-note replay", "limit": 1}}
        candidate = context["candidates"][0]
        if candidate["outcome"]:
            return {"tool": "finish_run", "arguments": {"reason": "Replay case completed"}}
        if candidate["read_status"] == "pending":
            return {"tool": "read_source", "arguments": {"candidate_id": candidate["id"]}}
        return {"tool": "propose_note", "arguments": {
            "candidate_id": candidate["id"], "decision": "include", "reason": "Replay original note",
            "note": copy.deepcopy(self.case["note"]),
        }}

    async def search(self, query, limit, allowed_domains):
        return [{"url": self.case["document"]["url"], "title": self.case["note"]["title"]}]

    async def read(self, url):
        return copy.deepcopy(self.case["document"])

    async def review_note(self, note):
        return await self.live.review_note(note)

    async def aclose(self):
        await self.live.aclose()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, action="append", required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    cases = [case for source in args.source for case in load_notes(source)]
    if not 1 <= len(cases) <= 10:
        raise ValueError("Replay requires 1–10 archived notes")
    args.data_dir.mkdir(parents=True, exist_ok=False)
    settings = replace(Settings.from_env(), mode="live", data_dir=args.data_dir,
                       max_search_calls=1, max_candidates=1, max_read_calls=1,
                       max_model_calls=8, max_seconds=120)
    settings.validate_live()
    store = Store(settings.data_dir)
    report = {"mode": "controlled_archived_note_replay", "model_reviews": "live",
              "planning_and_reading": "deterministic_replay", "fresh_search": False,
              "human_reviewed": False, "case_count": len(cases), "cases": [],
              "general_accuracy": None}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    for case in cases:
        topic = store.create_topic({"title": "原笔记证据审查回放",
                                    "description": "使用原始笔记和已有正文验证新增语义审查关卡。"})
        provider = ReplayProvider(LiveProvider(settings), case)
        runtime = Runtime(store, settings, provider)
        await runtime.start()
        try:
            run = await runtime.wait((await runtime.enqueue(topic["id"]))["id"])
        finally:
            await runtime.close()
        result = store.get_results(run["id"])
        candidates = store.list_candidates(run["id"])
        reviews = candidates[0].get("note_reviews", []) if candidates else []
        last = reviews[-1]["review"] if reviews else None
        report["cases"].append({
            "source_document_id": case["document_id"], "source_version_id": case["version_id"],
            "source_dir": case["source_dir"], "title": case["note"]["title"],
            "topic_id": topic["id"], "run_id": run["id"], "status": run["status"],
            "counters": run["counters"], "budget": run["budget"], "review": last,
            "items": [{"outcome": item["outcome"], "reason": item["reason"]} for item in result["items"]],
        })
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps({"run_id": run["id"], "counters": run["counters"],
                          "review_stage": last.get("stage") if last else None,
                          "passed": last.get("passed") if last else None}), flush=True)
    print(json.dumps({"report": str(args.output), "completed_cases": len(report["cases"])}), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
