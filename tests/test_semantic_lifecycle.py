"""Deterministic review integration checks, no remote model calls."""

import asyncio
import json

import pytest
from test_core import SyntheticProvider, topic
from test_semantic_runtime import ReviewedProvider

from topicwatch.config import Settings
from topicwatch.providers.live import ProviderError, TransientProviderError
from topicwatch.runtime import Runtime
from topicwatch.store import Store


@pytest.mark.parametrize("failure", ["missing_reviewer", "schema", "provider_error", "forged_pass"])
async def test_unavailable_or_forged_review_never_archives(tmp_path, failure):
    secret = "review-secret-never-persist"

    class FailingProvider(ReviewedProvider):
        async def review_note(self, note):
            if failure == "provider_error":
                raise ProviderError("Service failed " + secret)
            if failure == "schema":
                return {"passed": True, "raw": secret}
            result = await super().review_note(note)
            result["passed"] = True
            return result

    store = Store(tmp_path)
    provider = SyntheticProvider() if failure == "missing_reviewer" else FailingProvider()
    t = topic(store)
    runtime = Runtime(store, Settings(mode="live", data_dir=tmp_path, llm_api_key=secret), provider)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert not store.list_documents(t["id"])
        assert run["counters"]["needs_review"] == 1
        item = store.get_results(run["id"])["items"][0]
        review = item["note_reviews"][-1]["review"]
        assert review["passed"] is False
        assert review["stage"] == ("semantic" if failure == "forged_pass" else "unavailable")
        assert secret not in json.dumps([item, store.list_events(run["id"])])
    finally:
        await runtime.close()


async def test_review_attempts_share_persisted_model_budget(tmp_path):
    class RetryingProvider(ReviewedProvider):
        verdict = "supported"
        attempts = 0

        async def review_note(self, note):
            self.attempts += 1
            if self.attempts < 3:
                raise TransientProviderError("http_503")
            return await super().review_note(note)

    store = Store(tmp_path)
    provider = RetryingProvider()
    t = topic(store)
    runtime = Runtime(store, Settings(mode="live", data_dir=tmp_path, max_model_calls=7), provider)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["counters"]["new"] == 1
        assert provider.attempts == 3
        assert run["budget"]["model_calls"] == 7
        assert len([e for e in store.list_events(run["id"]) if e["type"] == "call_retry"]) == 2
    finally:
        await runtime.close()


async def test_budget_exhaustion_before_review_preserves_unapproved_draft(tmp_path):
    store = Store(tmp_path)
    provider = ReviewedProvider()
    t = topic(store)
    runtime = Runtime(store, Settings(mode="live", data_dir=tmp_path, max_model_calls=3), provider)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["budget"]["model_calls"] == 3
        assert provider.reviews == 0
        assert not store.list_documents(t["id"])
        pending = Store(tmp_path).get_results(run["id"])["pending"][0]
        assert pending["note_reviews"][-1]["review"]["status"] == "pending"
        assert pending["note_reviews"][-1]["draft"]["summary"]
    finally:
        await runtime.close()


@pytest.mark.parametrize("suppress_cancel", [False, True])
async def test_cancelled_review_never_accepts_even_a_late_pass(tmp_path, suppress_cancel):
    started = asyncio.Event()

    class WaitingProvider(ReviewedProvider):
        verdict = "supported"

        async def review_note(self, note):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if not suppress_cancel:
                    raise
            return await super().review_note(note)

    store = Store(tmp_path)
    t = topic(store)
    runtime = Runtime(store, Settings(mode="live", data_dir=tmp_path), WaitingProvider())
    await runtime.start()
    try:
        run = await runtime.enqueue(t["id"])
        await asyncio.wait_for(started.wait(), 3)
        await runtime.cancel(run["id"])
        assert store.get_run(run["id"])["status"] == "cancelled"
        assert not store.list_documents(t["id"])
        pending = store.get_results(run["id"])["pending"][0]
        assert pending["note_reviews"][-1]["review"]["status"] == "pending"
        assert not any(e["review"].get("passed") for e in pending["note_reviews"])
    finally:
        await runtime.close()


async def test_bad_quote_retains_redacted_draft_and_specific_diagnostic(tmp_path):
    secret = "draft-secret-never-persist"

    class BadQuoteProvider(ReviewedProvider):
        async def action(self, context):
            action = await super().action(context)
            if action["tool"] == "propose_note":
                action["arguments"]["note"]["evidence"][0]["quote"] = "Invented " + secret
            return action

    store = Store(tmp_path)
    t = topic(store)
    provider = BadQuoteProvider()
    runtime = Runtime(store, Settings(mode="live", data_dir=tmp_path, llm_api_key=secret), provider)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        item = Store(tmp_path).get_results(run["id"])["items"][0]
        last = item["note_reviews"][-1]
        assert last["review"]["diagnostics"][0]["code"] == "quote_not_found"
        assert last["review"]["diagnostics"][0]["path"] == ["evidence", 0, "quote"]
        assert "Invented [REDACTED]" in last["draft"]["evidence"][0]["quote"]
        assert secret not in json.dumps(item)
        assert provider.reviews == 0
        assert not store.list_documents(t["id"])
    finally:
        await runtime.close()
