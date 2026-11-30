"""Resume the original real rejection; revision actions and re-review are live.

The recorded rejection is an explicit checkpoint, not a new model judgment. This
avoids depending on the reviewer's nondeterministic detection to reach the repair
under test. Original drafts/reports/databases remain read-only.
"""

import argparse
import asyncio
import copy
import json
from dataclasses import replace
from pathlib import Path

from smoke_note_revision import RevisionProvider
from smoke_semantic_replay import load_notes

from topicwatch.config import Settings
from topicwatch.providers.live import LiveProvider
from topicwatch.runtime import Runtime
from topicwatch.store import Store


class RejectedCheckpointProvider(RevisionProvider):
    def __init__(self, live, case, recorded_review):
        super().__init__(live, case)
        self.recorded_review = recorded_review
        self.checkpoint_replayed = False

    async def review_note(self, note):
        if not self.checkpoint_replayed:
            if note != self.case["note"]:
                raise ValueError("Checkpoint draft changed")
            self.checkpoint_replayed = True
            return copy.deepcopy({key: self.recorded_review[key] for key in (
                "claims", "limitations_consistent", "limitations_reason", "model")})
        return await super().review_note(note)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("data/semantic-gate-live"))
    parser.add_argument("--baseline", type=Path, default=Path("verification/note-revision-replay.json"))
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists() or args.data_dir.exists():
        raise FileExistsError("Use new output and data directory; previous evidence must be preserved")
    baseline = json.loads(args.baseline.read_text())
    original = next(e for e in baseline["results"]["items"][0]["note_reviews"]
                    if e["review"].get("stage") == "semantic" and e["review"].get("status") == "failed")
    case = next(c for c in load_notes(args.source) if c["document_id"] == baseline["source_document_id"])
    if case["note"] != original["draft"]:
        raise ValueError("Source draft differs from recorded rejection")
    settings = replace(Settings.from_env(), mode="live", data_dir=args.data_dir,
                       max_search_calls=1, max_candidates=1, max_read_calls=1,
                       max_model_calls=12, max_seconds=240)
    settings.validate_live()
    args.data_dir.mkdir(parents=True, exist_ok=False)
    store = Store(args.data_dir)
    # Preserve the original user task; the new preservation policy comes from Runtime/protocol.
    topic = store.create_topic({key: baseline["results"]["config_snapshot"][key]
                                for key in ("title", "description", "max_new_items")})
    provider = RejectedCheckpointProvider(LiveProvider(settings), case, original["review"])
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
    passed = bool(len(semantic) >= 2 and semantic[0]["status"] == "failed"
                  and semantic[-1]["status"] == "passed" and 2 <= attempts <= 3
                  and run["counters"]["new"] == 1 and run["counters"]["needs_review"] == 0
                  and provider.live_action_attempts > 0 and provider.live_review_attempts > 0)
    report = {"mode": "controlled_live_revision_from_recorded_rejection",
              "initial_review_origin": "recorded_live_failure", "initial_review_live_this_run": False,
              "initial_review_baseline": str(args.baseline), "fresh_search": False, "fresh_read": False,
              "revision_actions_and_reviews": "live_model", "human_reviewed": False,
              "general_accuracy": None, "source_document_id": case["document_id"],
              "source_version_id": case["version_id"], "topic_id": topic["id"], "run_id": run["id"],
              "status": run["status"], "stop_reason": run["stop_reason"], "counters": run["counters"],
              "budget": run["budget"], "note_attempts": attempts,
              "recorded_review_calls": int(provider.checkpoint_replayed),
              "live_action_attempts": provider.live_action_attempts,
              "live_review_attempts": provider.live_review_attempts,
              "results": store.get_results(run["id"]), "documents": store.list_documents(topic["id"]),
              "revision_path_verified": passed}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({key: report[key] for key in (
        "run_id", "status", "counters", "note_attempts", "recorded_review_calls",
        "live_action_attempts", "live_review_attempts", "revision_path_verified")}), flush=True)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
