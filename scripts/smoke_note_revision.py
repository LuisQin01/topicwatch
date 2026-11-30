"""Real-model revision of a preserved failed note; no fresh search or reading.

The original draft and source snapshot are seeded unchanged. Subsequent decisions
and all semantic reviews use LiveProvider through the production Runtime budget.
"""

import argparse
import asyncio
import json
from dataclasses import replace
from pathlib import Path

from smoke_semantic_replay import ReplayProvider, load_notes

from topicwatch.config import Settings
from topicwatch.providers.live import LiveProvider
from topicwatch.runtime import Runtime
from topicwatch.store import Store


class RevisionProvider(ReplayProvider):
    def __init__(self, live, case):
        super().__init__(live, case)
        self.seeded = False
        self.live_action_attempts = 0
        self.live_review_attempts = 0

    async def action(self, context):
        if self.seeded:
            self.live_action_attempts += 1
            return await self.live.action(context)
        action = await super().action(context)
        if action["tool"] == "propose_note":
            self.seeded = True
        return action

    async def review_note(self, note):
        self.live_review_attempts += 1
        return await self.live.review_note(note)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("data/semantic-gate-live"))
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    case = next(c for c in load_notes(args.source)
                if c["document_id"] == "449d9e69-11b6-480e-be98-6956832a876e")
    settings = replace(Settings.from_env(), mode="live", data_dir=args.data_dir,
                       max_search_calls=1, max_candidates=1, max_read_calls=1,
                       max_model_calls=12, max_seconds=240)
    settings.validate_live()
    args.data_dir.mkdir(parents=True, exist_ok=False)
    store = Store(args.data_dir)
    topic = store.create_topic({"title": "依据审查反馈修订引用笔记",
                                "description": "请根据审查反馈修订当前候选，必要时扩大已读取正文中的引用或缩窄结论，不添加未被支持事实；无需搜索新的来源。",
                                "max_new_items": 1})
    provider = RevisionProvider(LiveProvider(settings), case)
    runtime = Runtime(store, settings, provider)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(topic["id"]))["id"])
    finally:
        await runtime.close()
    candidates = store.list_candidates(run["id"])
    history = candidates[0].get("note_reviews", []) if candidates else []
    semantic = [e["review"] for e in history if e["review"].get("stage") == "semantic"
                and e["review"].get("status") in {"failed", "passed"}]
    attempts = candidates[0].get("note_attempts", 0) if candidates else 0
    documents = store.list_documents(topic["id"])
    report = {"mode": "controlled_live_note_revision", "fresh_search": False, "fresh_read": False,
              "initial_planning_and_draft": "unchanged_archived_note_replay",
              "revision_actions_and_reviews": "live_model", "human_reviewed": False,
              "general_accuracy": None, "source_document_id": case["document_id"],
              "source_version_id": case["version_id"], "topic_id": topic["id"], "run_id": run["id"],
              "status": run["status"], "stop_reason": run["stop_reason"], "counters": run["counters"],
              "budget": run["budget"], "note_attempts": attempts,
              "live_action_attempts": provider.live_action_attempts,
              "live_review_attempts": provider.live_review_attempts,
              "results": store.get_results(run["id"]), "documents": documents,
              "revision_path_verified": bool(semantic and semantic[0]["status"] == "failed"
                                             and semantic[-1]["status"] == "passed"
                                             and 2 <= attempts <= 3 and run["counters"]["new"] == 1
                                             and run["counters"]["needs_review"] == 0
                                             and provider.live_action_attempts > 0)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({key: report[key] for key in ("run_id", "status", "stop_reason", "counters",
                                                  "note_attempts", "live_action_attempts",
                                                  "live_review_attempts", "revision_path_verified")}), flush=True)
    return 0 if report["revision_path_verified"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
