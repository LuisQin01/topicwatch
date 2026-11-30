"""Deterministic gate/lifecycle tests, not measurements of model accuracy."""

import pytest
from test_core import SyntheticProvider, topic

from topicwatch.config import Settings
from topicwatch.runtime import Runtime
from topicwatch.store import Store


class ReviewedProvider(SyntheticProvider):
    verdict = "partial"

    def __init__(self):
        super().__init__()
        self.reviews = 0

    async def review_note(self, note):
        self.reviews += 1
        return {
            "model": "synthetic-reviewer",
            "claims": [{"claim_id": f"{section}:{index}", "verdict": self.verdict,
                        "reason": "Synthetic reviewer verdict"}
                       for section in ("summary", "key_points")
                       for index, _ in enumerate(note[section])],
            "limitations_consistent": True, "limitations_reason": "No contradiction",
        }


async def test_live_partial_support_blocks_archive_and_preserves_draft(tmp_path):
    store = Store(tmp_path)
    provider = ReviewedProvider()
    t = topic(store)
    runtime = Runtime(store, Settings(mode="live", data_dir=tmp_path), provider)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert store.list_documents(t["id"]) == []
        assert run["counters"]["needs_review"] == 1
        assert provider.reviews == 1
        assert run["budget"]["model_calls"] == 5
        item = Store(tmp_path).get_results(run["id"])["items"][0]
        assert item["note_reviews"][-1]["review"]["passed"] is False
        assert item["note_reviews"][-1]["review"]["stage"] == "semantic"
        assert item["note_reviews"][-1]["review"]["claims"][0]["verdict"] == "partial"
        assert item["note_reviews"][-1]["draft"]["summary"]
    finally:
        await runtime.close()


@pytest.mark.parametrize("verdict,archived", [("supported", True), ("unsupported", False)])
async def test_archive_requires_complete_supported_review(tmp_path, verdict, archived):
    store = Store(tmp_path)
    provider = ReviewedProvider()
    provider.verdict = verdict
    t = topic(store)
    runtime = Runtime(store, Settings(mode="live", data_dir=tmp_path), provider)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert bool(store.list_documents(t["id"])) is archived
        item = store.get_results(run["id"])["items"][0]
        assert item["outcome"] == ("new" if archived else "needs_review")
        assert item["note_reviews"][-1]["review"]["passed"] is archived
        assert run["budget"]["model_calls"] == 5
    finally:
        await runtime.close()


async def test_model_requested_review_retains_draft(tmp_path):
    class UncertainProvider(SyntheticProvider):
        async def action(self, context):
            action = await super().action(context)
            if action["tool"] == "propose_note":
                action["arguments"]["decision"] = "needs_review"
            return action

    store = Store(tmp_path)
    t = topic(store)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), UncertainProvider())
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        item = store.get_results(run["id"])["items"][0]
        assert item["outcome"] == "needs_review"
        assert item["note_reviews"] and item["note_reviews"][-1]["draft"]["summary"]
    finally:
        await runtime.close()
