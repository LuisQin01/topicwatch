"""Bounded revisions use the real runtime/store; all provider material is synthetic."""

import asyncio
import copy
import json
import time

import httpx
import pytest
from test_core import SyntheticProvider, topic
from test_semantic_runtime import ReviewedProvider

from topicwatch.config import Settings
from topicwatch.runtime import Runtime
from topicwatch.store import Store


class RevisingProvider(ReviewedProvider):
    def __init__(self, always_fail=False):
        super().__init__()
        self.always_fail = always_fail
        self.contexts = []

    async def action(self, context):
        self.contexts.append(copy.deepcopy(context))
        candidates = context["candidates"]
        if candidates and candidates[0]["outcome"] == "needs_review":
            context = copy.deepcopy(context)
            context["candidates"][0]["outcome"] = None
        return await super().action(context)

    async def review_note(self, note):
        self.verdict = "partial" if self.always_fail or not self.reviews else "supported"
        return await super().review_note(note)


async def test_failed_note_can_be_revised_and_counted_once(tmp_path):
    store = Store(tmp_path)
    t = topic(store)
    provider = RevisingProvider()
    runtime = Runtime(store, Settings(mode="live", data_dir=tmp_path), provider)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["counters"]["new"] == 1
        assert run["counters"]["needs_review"] == 0
        assert run["counters"]["pending"] == 0
        candidate = Store(tmp_path).list_candidates(run["id"])[0]
        assert candidate["note_attempts"] == 2
        reviews = candidate["note_reviews"]
        assert any(entry["review"].get("passed") is False for entry in reviews)
        assert reviews[-1]["review"]["passed"] is True
        assert provider.reviews == 2
        assert run["budget"]["model_calls"] == 7
        assert len(store.list_documents(t["id"])) == 1
    finally:
        await runtime.close()


async def test_persistent_failure_stops_after_three_include_attempts(tmp_path):
    store = Store(tmp_path)
    provider = RevisingProvider(always_fail=True)
    runtime = Runtime(store, Settings(mode="live", data_dir=tmp_path), provider)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(topic(store)["id"]))["id"])
        candidate = Store(tmp_path).list_candidates(run["id"])[0]
        assert candidate["note_attempts"] == provider.reviews == 3
        assert run["last_tool_result"]["code"] == "revision_limit"
        assert run["counters"]["needs_review"] == 1
        assert run["counters"]["new"] == run["counters"]["pending"] == 0
        assert len([e for e in candidate["note_reviews"] if e["review"]["status"] == "failed"]) == 3
    finally:
        await runtime.close()


async def test_http_draft_diagnostics_guide_structural_and_semantic_revisions(tmp_path):
    from test_providers_live import live_settings

    from topicwatch.providers.live import LiveProvider

    synthetic = SyntheticProvider()
    base = await synthetic.action({"candidates": [{"id": "placeholder", "outcome": None,
                                                   "read_status": "read"}]})
    contexts = []
    reviewed = []
    secret = "synthetic-private-marker"

    def respond(request):
        payload = json.loads(request.content)
        context = json.loads(payload["messages"][1]["content"])
        if "candidates" in context:
            contexts.append(context)
            candidate = context["candidates"][0]
            if candidate["outcome"] == "new":
                result = {"tool": "finish_run", "arguments": {"reason": "Revision accepted"}}
            else:
                result = copy.deepcopy(base)
                result["arguments"]["candidate_id"] = candidate["id"]
                if len(contexts) == 1:
                    del result["arguments"]["note"]["summary"][0]["evidence_ids"]
                else:
                    revision = candidate["revision"]
                    assert revision["allowed"] is True
                    if len(contexts) == 2:
                        assert revision["attempts"] == 1 and revision["remaining"] == 2
                        assert revision["diagnostics"][0]["path"] == ["summary", 0, "evidence_ids"]
                    else:
                        assert revision["attempts"] == 2 and revision["remaining"] == 1
                        assert revision["claims"][0]["claim_id"] == "summary:0"
                        assert revision["claims"][0]["verdict"] == "partial"
                        assert revision["claims"][0]["reason"] == "Narrow this claim [REDACTED]"
                        assert revision["draft_claims"][0]["evidence_ids"] == ["e1"]
                        result["arguments"]["note"]["summary"][0]["text"] = "This synthetic study compares methods."
        else:
            reviewed.append(context)
            result = {"claims": [{"claim_id": claim["claim_id"],
                                  "verdict": "partial" if len(reviewed) == 1 else "supported",
                                  "reason": "Narrow this claim " + secret}
                                 for claim in context["claims"]],
                      "limitations_consistent": True, "limitations_reason": "Consistent"}
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                                                     "message": {"content": json.dumps(result)}}]})

    settings = live_settings()
    settings.llm_api_key = secret
    provider = LiveProvider(settings, transport=httpx.MockTransport(respond))
    store = Store(tmp_path)
    t = topic(store)
    run = store.create_run(t["id"], "live")
    store.add_candidate(run["id"], {"url": synthetic.url}, "synthetic", synthetic.url)
    candidate = store.list_candidates(run["id"])[0]
    store.update_candidate(run["id"], candidate["id"], read_status="read",
                           document=await synthetic.read(synthetic.url))
    runtime = Runtime(store, Settings(mode="live", data_dir=tmp_path, llm_api_key=secret), provider)
    await runtime.start()
    try:
        result = await runtime.wait(run["id"])
        assert result["counters"]["new"] == 1, result
        assert result["counters"]["needs_review"] == 0
        assert len(reviewed) == 2
        assert len(contexts) == 4
        assert secret not in json.dumps(contexts)
        saved = Store(tmp_path).list_candidates(run["id"])[0]
        assert saved["note_attempts"] == 3
        assert [e["review"]["stage"] for e in saved["note_reviews"]
                if e["review"]["status"] == "failed"] == ["structural", "semantic"]
        assert saved["note_reviews"][-1]["review"]["passed"] is True
    finally:
        await runtime.close()


async def prepared(tmp_path, **settings_kwargs):
    store = Store(tmp_path)
    provider = ReviewedProvider()
    settings = Settings(mode="live", data_dir=tmp_path, **settings_kwargs)
    run = store.create_run(topic(store)["id"], "live")
    store.update_run(run["id"], status="running",
                     budget={**run["budget"], "limits": settings.budget_limits()})
    store.add_candidate(run["id"], {"url": provider.url}, "synthetic", provider.url)
    candidate = store.list_candidates(run["id"])[0]
    candidate = store.update_candidate(run["id"], candidate["id"], read_status="read",
                                       document=await provider.read(provider.url))
    args = (await provider.action({"candidates": [candidate]}))["arguments"]
    runtime = Runtime(store, settings, provider)
    runtime._last_tick = time.monotonic()
    return store, runtime, run["id"], args


async def test_revision_context_preserves_diagnostics_and_source_within_budget(tmp_path):
    from topicwatch.providers.protocol import build_context

    store, runtime, run_id, args = await prepared(tmp_path)
    claim = {"text": "Long synthetic claim. " * 200, "evidence_ids": ["e1"]}
    args["note"]["summary"] = [claim] * 30
    args["note"]["key_points"] = [claim] * 30
    await runtime._tool(run_id, "propose_note", args)
    candidate = store.candidate(run_id, args["candidate_id"])
    others = [{**candidate, "id": f"decided-{i}", "outcome": "excluded"} for i in range(25)]
    context = {"topic": store.get_run(run_id)["config_snapshot"],
               "candidates": others + [candidate], "library": [{"title": "noise" * 500}] * 20}
    serialized, truncated = build_context(context, 4096)
    assert len(serialized) <= 4096 and truncated
    bounded = json.loads(serialized)["candidates"][0]
    assert bounded["id"] == args["candidate_id"]
    assert bounded["revision"]["claims"][0]["claim_id"] == "summary:0"
    assert bounded["revision"]["claims"][0]["reason"]
    assert bounded["revision"]["draft_claims"][0]["evidence_ids"] == ["e1"]
    assert bounded["document"]["paragraphs"][0]["id"] == "p001"
    assert "note_reviews" not in serialized


async def test_revision_budget_refusal_preserves_prior_outcome_and_attempts(tmp_path):
    from topicwatch.runtime import BudgetExceeded

    store, runtime, run_id, args = await prepared(tmp_path, max_model_calls=1)
    await runtime._tool(run_id, "propose_note", args)
    before = store.candidate(run_id, args["candidate_id"])
    with pytest.raises(BudgetExceeded, match="revision budget"):
        await runtime._tool(run_id, "propose_note", args)
    assert store.candidate(run_id, args["candidate_id"]) == before
    assert store.get_run(run_id)["counters"]["needs_review"] == 1
    assert store.get_run(run_id)["budget"]["model_calls"] == 1


async def test_restart_resume_preserves_attempt_limit_and_budget(tmp_path):
    store, runtime, run_id, args = await prepared(tmp_path)
    await runtime._tool(run_id, "propose_note", args)
    budget = store.get_run(run_id)["budget"]
    provider = RevisingProvider(always_fail=True)
    restarted = Runtime(Store(tmp_path), runtime.settings, provider)
    await restarted.start()
    try:
        assert store.get_run(run_id)["status"] == "interrupted"
        assert store.candidate(run_id, args["candidate_id"])["note_attempts"] == 1
        await restarted.resume(run_id)
        result = await restarted.wait(run_id)
        assert provider.reviews == 2
        assert store.candidate(run_id, args["candidate_id"])["note_attempts"] == 3
        assert result["budget"]["model_calls"] > budget["model_calls"]
        assert result["budget"]["elapsed_seconds"] >= budget["elapsed_seconds"]
        assert result["counters"]["needs_review"] == 1
    finally:
        await restarted.close()


async def test_cancel_during_revision_preserves_history_without_archive(tmp_path):
    store, runtime, run_id, args = await prepared(tmp_path)
    await runtime._tool(run_id, "propose_note", args)
    entered = asyncio.Event()
    release = asyncio.Event()

    class DelayedReview(ReviewedProvider):
        async def review_note(self, note):
            entered.set()
            await release.wait()
            self.verdict = "supported"
            return await super().review_note(note)

    runtime.provider = DelayedReview()
    task = asyncio.create_task(runtime._tool(run_id, "propose_note", args))
    await asyncio.wait_for(entered.wait(), 2)
    await runtime.cancel(run_id)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    saved = Store(tmp_path).candidate(run_id, args["candidate_id"])
    assert saved["note_attempts"] == 2
    assert any(e["review"].get("passed") is False for e in saved["note_reviews"])
    assert saved["note_reviews"][-1]["review"]["stage"] == "unavailable"
    assert not store.list_documents(store.get_run(run_id)["topic_id"])
    assert store.get_run(run_id)["counters"]["pending"] == 1
    assert store.begin_note_attempt(run_id, args["candidate_id"], args["note"]) == "run_inactive"
    restarted = Runtime(Store(tmp_path), runtime.settings, ReviewedProvider())
    await restarted.start()
    try:
        assert store.get_run(run_id)["status"] == "cancelled"
        assert store.candidate(run_id, args["candidate_id"])["note_attempts"] == 2
        with pytest.raises(RuntimeError, match="Only interrupted"):
            await restarted.resume(run_id)
    finally:
        await restarted.close()


@pytest.mark.parametrize("decision", ["exclude", "needs_review"])
async def test_switching_decision_cannot_reset_failed_revision(tmp_path, decision):
    store, runtime, run_id, args = await prepared(tmp_path)
    await runtime._tool(run_id, "propose_note", args)
    before = store.candidate(run_id, args["candidate_id"])
    code, _ = await runtime._tool(run_id, "propose_note", {**args, "decision": decision})
    assert code == "already_decided"
    assert store.candidate(run_id, args["candidate_id"]) == before
    assert isinstance(runtime.provider, ReviewedProvider)
    runtime.provider.verdict = "supported"
    await runtime._tool(run_id, "propose_note", args)
    assert store.candidate(run_id, args["candidate_id"])["note_attempts"] == 2
    assert store.get_run(run_id)["counters"]["new"] == 1
    assert store.get_run(run_id)["counters"]["needs_review"] == 0


@pytest.mark.parametrize("boundary", ["unavailable", "model_requested", "new_limit", "excluded",
                                       "archived", "unread", "other_run", "cancel_event", "intent"])
async def test_non_revisable_candidates_are_not_reopened(tmp_path, boundary):
    store, runtime, run_id, args = await prepared(tmp_path)
    if boundary == "archived":
        assert isinstance(runtime.provider, ReviewedProvider)
        runtime.provider.verdict = "supported"
    decision = "exclude" if boundary == "excluded" else "needs_review" if boundary == "model_requested" else "include"
    await runtime._tool(run_id, "propose_note", {**args, "decision": decision})
    if boundary in {"unavailable", "new_limit"}:
        store.save_note_review(run_id, args["candidate_id"], args["note"], {
            "stage": "unavailable" if boundary == "unavailable" else "semantic",
            "status": "failed" if boundary == "unavailable" else "passed", "passed": boundary == "new_limit",
        })
    elif boundary == "unread":
        store.update_candidate(run_id, args["candidate_id"], read_status="pending")
    elif boundary == "cancel_event":
        store.event(run_id, "cancel_requested")
    elif boundary == "intent":
        with store.connection() as db:
            db.execute("INSERT INTO archive_intents VALUES (?,?,?,?,?)",
                       ("synthetic-intent", run_id, args["candidate_id"], "pending", "{}"))
    other_id = store.create_run(topic(store)["id"], "live")["id"] if boundary == "other_run" else run_id
    before = store.candidate(run_id, args["candidate_id"])
    counters = store.get_run(run_id)["counters"]
    result = store.begin_note_attempt(other_id, args["candidate_id"], args["note"])
    assert result == ("invalid_candidate" if boundary == "other_run" else
                      "run_inactive" if boundary == "cancel_event" else "already_decided")
    assert store.candidate(run_id, args["candidate_id"]) == before
    assert store.get_run(run_id)["counters"] == counters


async def test_model_requested_review_is_not_an_include_attempt(tmp_path):
    from topicwatch.store import note_revision_state

    store, runtime, run_id, args = await prepared(tmp_path)
    await runtime._tool(run_id, "propose_note", {**args, "decision": "needs_review"})
    revision = note_revision_state(store.candidate(run_id, args["candidate_id"]))
    assert revision == {"attempts": 0, "remaining": 3, "allowed": False}


async def test_malformed_drafts_consume_persisted_attempts_without_semantic_calls(tmp_path):
    store, runtime, run_id, args = await prepared(tmp_path)
    args["note"] = {}
    for count in range(1, 4):
        result = await runtime._tool(run_id, "propose_note", args)
        assert result[0] == "invalid_evidence"
        candidate = Store(tmp_path).candidate(run_id, args["candidate_id"])
        assert candidate["note_attempts"] == count
        assert store.get_run(run_id)["counters"]["needs_review"] == 1
    before = store.candidate(run_id, args["candidate_id"])
    result = await runtime._tool(run_id, "propose_note", args)
    assert result[0] == "revision_limit"
    assert store.candidate(run_id, args["candidate_id"]) == before
    assert store.get_run(run_id)["budget"]["model_calls"] == 0
    assert len([e for e in before["note_reviews"] if e["review"]["status"] == "failed"]) == 3


async def test_revised_note_still_obeys_new_item_limit(tmp_path):
    store, runtime, run_id, args = await prepared(tmp_path)
    run = store.get_run(run_id)
    store.update_run(run_id, config_snapshot={**run["config_snapshot"], "max_new_items": 1})
    assert isinstance(runtime.provider, ReviewedProvider)
    provider = runtime.provider
    provider.verdict = "supported"
    await runtime._tool(run_id, "propose_note", args)
    provider.url += "-second"
    provider.body += " A second synthetic source."
    store.add_candidate(run_id, {"url": provider.url}, "synthetic", provider.url)
    candidate = store.list_candidates(run_id)[-1]
    candidate = store.update_candidate(run_id, candidate["id"], read_status="read",
                                       document=await provider.read(provider.url))
    args = (await provider.action({"candidates": [candidate]}))["arguments"]
    provider.verdict = "partial"
    await runtime._tool(run_id, "propose_note", args)
    provider.verdict = "supported"
    await runtime._tool(run_id, "propose_note", args)
    before = store.candidate(run_id, candidate["id"])
    assert before["reason"] == "New-item limit reached"
    assert before["note_attempts"] == 2
    assert before["note_reviews"][-1]["review"]["passed"] is True
    result = await runtime._tool(run_id, "propose_note", args)
    assert result[0] == "already_decided"
    assert store.candidate(run_id, candidate["id"]) == before
    assert store.get_run(run_id)["counters"]["new"] == 1
    assert store.get_run(run_id)["counters"]["needs_review"] == 1


async def test_elapsed_budget_during_revision_keeps_history_and_consumed_attempt(tmp_path):
    from topicwatch.runtime import BudgetExceeded

    store, runtime, run_id, args = await prepared(tmp_path)
    await runtime._tool(run_id, "propose_note", args)

    class ExpiringReview(ReviewedProvider):
        async def review_note(self, note):
            budget = store.get_run(run_id)["budget"]
            budget["elapsed_seconds"] = budget["limits"]["max_seconds"]
            store.update_run(run_id, budget=budget)
            self.verdict = "supported"
            return await super().review_note(note)

    runtime.provider = ExpiringReview()
    with pytest.raises(BudgetExceeded, match="Elapsed time"):
        await runtime._tool(run_id, "propose_note", args)
    candidate = Store(tmp_path).candidate(run_id, args["candidate_id"])
    assert candidate["note_attempts"] == 2
    assert candidate["note_reviews"][-1]["review"]["stage"] == "unavailable"
    assert any(e["review"].get("passed") is False for e in candidate["note_reviews"])
    assert not any(e["review"].get("passed") is True for e in candidate["note_reviews"])
    assert store.get_run(run_id)["counters"]["pending"] == 1
    assert store.get_run(run_id)["counters"]["new"] == 0
    assert not store.list_documents(store.get_run(run_id)["topic_id"])
