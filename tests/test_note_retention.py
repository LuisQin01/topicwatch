"""Information preservation through production Runtime, using a recorded live failure.

The original document/drafts are real saved artifacts; review responses here are
recorded or synthetic. These tests establish control flow, not model accuracy.
"""

import copy
import json
from pathlib import Path

import pytest
from test_note_revision import prepared

FIXTURE = Path(__file__).parent / "fixtures" / "note-retention.json"


def failure_case():
    return json.loads(FIXTURE.read_text())


class RecordedReview:
    def __init__(self, original_review):
        self.original_review = original_review
        self.calls = 0

    async def review_note(self, note):
        self.calls += 1
        if self.calls == 1:
            return {key: self.original_review[key] for key in (
                "claims", "limitations_consistent", "limitations_reason", "model")}
        return {"model": "synthetic-all-supported", "limitations_consistent": True,
                "limitations_reason": "Synthetic review for deterministic gate test",
                "claims": [{"claim_id": f"{section}:{index}", "verdict": "supported",
                            "reason": "Synthetic verdict"}
                           for section in ("summary", "key_points")
                           for index in range(len(note[section]))]}


async def original_failure(tmp_path):
    case = failure_case()
    store, runtime, run_id, args = await prepared(tmp_path)
    store.update_candidate(run_id, args["candidate_id"], document=case["document"])
    runtime.provider = RecordedReview(case["original_review"])
    args["note"] = copy.deepcopy(case["original"])
    await runtime._tool(run_id, "propose_note", args)
    return case, store, runtime, run_id, args


async def test_recorded_lossy_revision_must_not_archive(tmp_path):
    case, store, runtime, run_id, args = await original_failure(tmp_path)
    original_history = copy.deepcopy(store.candidate(run_id, args["candidate_id"])["note_reviews"])
    args["note"] = case["lossy_revision"]
    await runtime._tool(run_id, "propose_note", args)
    run = store.get_run(run_id)
    assert run["counters"]["new"] == 0, "Recorded revision deleted two supported points yet archived"
    assert run["counters"]["needs_review"] == 1
    saved = store.candidate(run_id, args["candidate_id"])
    assert saved["note_attempts"] == 2
    assert saved["note_reviews"][:len(original_history)] == original_history
    assert saved["note_reviews"][-1]["review"]["stage"] == "retention"
    missing = saved["note_reviews"][-1]["review"]["missing_claim_ids"]
    assert {"key_points:1", "key_points:2"} <= set(missing)
    assert not store.list_documents(run["topic_id"])
    assert isinstance(runtime.provider, RecordedReview)
    assert runtime.provider.calls == 1


async def test_original_failure_context_contains_all_claims_and_protected_evidence(tmp_path):
    from topicwatch.providers.protocol import build_context

    case, store, _runtime, run_id, args = await original_failure(tmp_path)
    candidate = store.candidate(run_id, args["candidate_id"])
    context = {"topic": store.get_run(run_id)["config_snapshot"], "candidates": [candidate]}
    serialized, _ = build_context(context, 48000)
    revision = json.loads(serialized)["candidates"][0]["revision"]
    assert len(revision["draft_claims"]) == 8, "Two supported points omitted from repair context"
    assert revision["protected_count"] == 7
    assert revision["protected_claims_complete"] is True
    protected = {c["claim_id"]: c for c in revision["protected_claims"]}
    for claim_id in ("key_points:1", "key_points:2"):
        index = int(claim_id.split(":")[1])
        assert protected[claim_id]["text"] == case["original"]["key_points"][index]["text"]
        assert protected[claim_id]["evidence"]
    assert revision["draft_claims"][0]["claim_id"] == "key_points:3"


def complete_repair(case):
    note = copy.deepcopy(case["original"])
    repaired_evidence = next(e for e in case["lossy_revision"]["evidence"] if e["id"] == "e10")
    note["evidence"] = [copy.deepcopy(repaired_evidence) if e["id"] == "e10" else e
                        for e in note["evidence"]]
    return note


async def test_retention_failure_can_be_repaired_after_reopening_store(tmp_path):
    from topicwatch.runtime import Runtime
    from topicwatch.store import Store, note_revision_state

    case, store, runtime, run_id, args = await original_failure(tmp_path)
    args["note"] = case["lossy_revision"]
    await runtime._tool(run_id, "propose_note", args)
    store = Store(tmp_path)
    saved = store.candidate(run_id, args["candidate_id"])
    assert note_revision_state(saved) == {"attempts": 2, "remaining": 1, "allowed": True}
    restarted = Runtime(store, runtime.settings, runtime.provider)
    restarted._last_tick = runtime._last_tick
    args["note"] = complete_repair(case)
    await restarted._tool(run_id, "propose_note", args)
    saved = store.candidate(run_id, args["candidate_id"])
    assert saved["note_attempts"] == 3
    assert saved["outcome"] == "new"
    assert store.get_run(run_id)["counters"]["needs_review"] == 0
    assert saved["note_reviews"][-1]["review"]["passed"] is True
    retention = [e["review"] for e in saved["note_reviews"] if e["review"]["stage"] == "retention"]
    assert [r["passed"] for r in retention] == [False, True]
    assert retention[-1]["protected_count"] == retention[-1]["retained_count"] == 7
    assert isinstance(runtime.provider, RecordedReview)
    assert runtime.provider.calls == 2


@pytest.mark.parametrize("change", ["drop", "paraphrase", "duplicate_instead", "move_section"])
async def test_same_length_or_same_citation_does_not_substitute_for_preservation(tmp_path, change):
    case, store, runtime, run_id, args = await original_failure(tmp_path)
    note = complete_repair(case)
    if change == "drop":
        note["key_points"].pop(1)
    elif change == "paraphrase":
        note["key_points"][1]["text"] = "SWE-bench Verified 经过专家审查。"
    elif change == "duplicate_instead":
        note["key_points"][1] = copy.deepcopy(note["key_points"][0])
    else:
        note["summary"].append(note["key_points"].pop(1))
    args["note"] = note
    result = await runtime._tool(run_id, "propose_note", args)
    assert result[0] == "retention_failed"
    assert store.get_run(run_id)["counters"]["new"] == 0


async def test_reorder_and_evidence_renumbering_preserve_information(tmp_path):
    case, store, runtime, run_id, args = await original_failure(tmp_path)
    note = complete_repair(case)
    for section in ("summary", "key_points"):
        note[section].reverse()
        for claim in note[section]:
            claim["evidence_ids"] = ["new-" + eid for eid in claim["evidence_ids"]]
    for evidence in note["evidence"]:
        evidence["id"] = "new-" + evidence["id"]
    args["note"] = note
    await runtime._tool(run_id, "propose_note", args)
    saved = store.candidate(run_id, args["candidate_id"])
    assert saved["outcome"] == "new"
    assert saved["note_reviews"][-1]["review"]["stage"] == "semantic"
    assert isinstance(runtime.provider, RecordedReview)
    assert runtime.provider.calls == 2


async def test_preserved_text_still_requires_fresh_citation_review(tmp_path):
    case, store, runtime, run_id, args = await original_failure(tmp_path)
    note = complete_repair(case)
    note["key_points"][1]["evidence_ids"] = ["e1"]
    from test_semantic_runtime import ReviewedProvider

    runtime.provider = ReviewedProvider()  # Synthetic partial verdict for the wrong citation.
    args["note"] = note
    await runtime._tool(run_id, "propose_note", args)
    saved = store.candidate(run_id, args["candidate_id"])
    assert saved["outcome"] == "needs_review"
    assert saved["note_reviews"][-2]["review"]["stage"] == "semantic"
    assert saved["note_reviews"][-1]["review"]["passed"] is False
    assert any(e["review"]["stage"] == "retention" and e["review"]["passed"]
               for e in saved["note_reviews"])
    assert runtime.provider.reviews == 1


async def test_truncated_context_does_not_reduce_persisted_protection(tmp_path):
    from topicwatch.providers.protocol import build_context

    case, store, runtime, run_id, args = await original_failure(tmp_path)
    candidate = store.candidate(run_id, args["candidate_id"])
    context = {"topic": store.get_run(run_id)["config_snapshot"], "candidates": [candidate]}
    serialized, truncated = build_context(context, 4096)
    revision = json.loads(serialized)["candidates"][0]["revision"]
    assert len(serialized) <= 4096 and truncated
    assert revision["protected_count"] == 7
    assert revision["protected_claims_complete"] is False
    assert len(revision["protected_claims"]) < 7
    args["note"] = case["lossy_revision"]
    await runtime._tool(run_id, "propose_note", args)
    saved = store.candidate(run_id, args["candidate_id"])
    assert saved["note_reviews"][-1]["review"]["protected_count"] == 7
    assert saved["outcome"] == "needs_review"


async def test_repeated_loss_or_structural_failure_cannot_reset_baseline(tmp_path):
    case, store, runtime, run_id, args = await original_failure(tmp_path)
    args["note"] = {}
    await runtime._tool(run_id, "propose_note", args)
    args["note"] = case["lossy_revision"]
    await runtime._tool(run_id, "propose_note", args)
    saved = store.candidate(run_id, args["candidate_id"])
    assert saved["note_reviews"][-1]["review"]["protected_count"] == 7
    assert saved["note_attempts"] == 3 and saved["outcome"] == "needs_review"
    args["note"] = complete_repair(case)
    assert (await runtime._tool(run_id, "propose_note", args))[0] == "revision_limit"
    assert store.candidate(run_id, args["candidate_id"]) == saved
