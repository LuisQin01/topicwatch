"""Post-run comparison against the preserved failure, outside model context.

Run smoke_note_revision.py into a NEW data directory/report first, then this
checker. It does not call a model or modify the databases, baseline, or drafts.
Exact-text preservation is a bounded repair contract, not a semantic recall metric.
"""

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from topicwatch.schemas import validate_note


def compare(reference, note, review):
    verdicts = {c["claim_id"]: c["verdict"] for c in review.get("claims", [])}
    reference_verdicts = {c["claim_id"]: c["verdict"] for c in reference["review"]["claims"]}
    evidence = {e["id"]: e for e in note.get("evidence", [])}
    rows = []
    for section in ("summary", "key_points"):
        for index, claim in enumerate(reference["draft"][section]):
            claim_id = f"{section}:{index}"
            if reference_verdicts[claim_id] != "supported":
                continue
            matches = [(i, c) for i, c in enumerate(note.get(section, [])) if c["text"] == claim["text"]]
            position, matched = matches[0] if matches else (None, None)
            rows.append({"original_claim_id": claim_id, "text": claim["text"],
                         "retained_verbatim": matched is not None,
                         "new_claim_id": f"{section}:{position}" if matched else None,
                         "fresh_verdict": verdicts.get(f"{section}:{position}") if matched else None,
                         "evidence": [evidence[eid] for eid in matched["evidence_ids"]] if matched else []})
    return {"criterion": "verbatim_text_in_original_section_plus_fresh_supported_citations",
            "protected_count": len(rows),
            "retained_verbatim_count": sum(r["retained_verbatim"] for r in rows),
            "retained_and_supported_count": sum(r["retained_verbatim"] and r["fresh_verdict"] == "supported"
                                                for r in rows),
            "claims": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=Path("verification/note-revision-replay.json"))
    parser.add_argument("--replay", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError("Choose a new output; previous acceptance evidence must be preserved")
    baseline = json.loads(args.baseline.read_text())
    replay = json.loads(args.replay.read_text())
    old_history = baseline["results"]["items"][0]["note_reviews"]
    reference = next(e for e in old_history if e["review"].get("stage") == "semantic"
                     and e["review"].get("status") == "failed")
    db_path = args.data_dir.resolve() / "topicwatch.sqlite3"
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
        candidate = json.loads(db.execute("SELECT payload FROM candidates WHERE run_id=?",
                                         (replay["run_id"],)).fetchone()[0])
        archived = [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM topic_documents WHERE topic_id=?", (replay["topic_id"],))]
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
    history = candidate.get("note_reviews", [])
    completed_reviews = [e for e in history if e["review"].get("stage") == "semantic"
                         and e["review"].get("status") in {"passed", "failed"}]
    final = completed_reviews[-1] if completed_reviews else {"draft": {}, "review": {}}
    note = archived[0]["note"] if len(archived) == 1 else {}
    comparison = compare(reference, note, final["review"])
    structural_valid = bool(note) and validate_note(note, candidate["document"]) == note
    old_comparison = compare(reference, old_history[-1]["draft"], old_history[-1]["review"])
    checks = {"seed_draft_unchanged": bool(history) and history[0]["draft"] == reference["draft"],
              "initial_review_rejected": bool(completed_reviews)
              and completed_reviews[0]["review"]["status"] == "failed",
              "revised_and_archived": replay["revision_path_verified"] and len(archived) == 1,
              "archive_equals_reviewed_draft": bool(note) and note == final["draft"],
              "fresh_review_passed": final["review"].get("passed") is True,
              "quotes_located_in_original_source": bool(structural_valid),
              "all_original_supported_claims_retained_and_supported": comparison["protected_count"] > 0
              and comparison["retained_and_supported_count"] == comparison["protected_count"],
              "old_loss_detected": old_comparison["retained_verbatim_count"] < old_comparison["protected_count"],
              "integrity_ok": integrity == "ok"}
    result = {"mode": "post_run_original_failure_comparison", "human_reviewed": False,
              "general_accuracy": None, "semantic_retention_rate": None,
              "baseline_sha256": hashlib.sha256(args.baseline.read_bytes()).hexdigest(),
              "replay_sha256": hashlib.sha256(args.replay.read_bytes()).hexdigest(),
              "run_id": replay["run_id"],
              "initial_review_origin": replay.get("initial_review_origin", "live_this_run"),
              "live_action_attempts": replay["live_action_attempts"],
              "live_review_attempts": replay["live_review_attempts"],
              "checks": checks, "accepted": all(checks.values()),
              "old_revision": old_comparison, "new_revision": comparison,
              "note_attempts": candidate.get("note_attempts"),
              "retention_reviews": [e["review"] for e in history if e["review"]["stage"] == "retention"],
              "history_count": len(history)}
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"accepted": result["accepted"], "checks": checks,
                      "protected_count": comparison["protected_count"],
                      "retained_and_supported_count": comparison["retained_and_supported_count"]},
                     ensure_ascii=False))
    return 0 if result["accepted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
