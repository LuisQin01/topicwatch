import asyncio
import json

import pytest
from test_core import SyntheticProvider, topic

from topicwatch.config import ConfigurationError, Settings
from topicwatch.providers.live import ProviderError
from topicwatch.reader.extract import ReaderError
from topicwatch.runtime import Runtime
from topicwatch.store import Store


async def seed_library(store, t, count):
    provider = SyntheticProvider()
    for index in range(count):
        provider.body = f"Synthetic archived evidence number {index} about reproducible research."
        provider.url = f"https://example.org/study-{index}"
        run = store.create_run(t["id"], "fixture")
        store.update_run(run["id"], status="running")
        store.add_candidate(run["id"], {"url": provider.url}, "seed", provider.url)
        candidate = store.list_candidates(run["id"])[0]
        store.update_candidate(run["id"], candidate["id"], document=await provider.read(provider.url), read_status="read")
        action = await provider.action({"candidates": store.list_candidates(run["id"])})
        store.archive(run["id"], candidate["id"], action["arguments"]["note"])
        store.update_run(run["id"], status="completed")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["read", "evidence"])
async def test_candidate_failure_feedback_is_not_reported_as_success(tmp_path, failure):
    seen = []

    class FailureProvider(SyntheticProvider):
        async def read(self, url):
            if failure == "read":
                raise ReaderError("Unsupported document format")
            return await super().read(url)

        async def action(self, context):
            seen.append(context)
            action = await super().action(context)
            if failure == "evidence" and action["tool"] == "propose_note":
                action["arguments"]["note"]["evidence"][0]["quote"] = "Invented quotation"
            return action

    store = Store(tmp_path)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), FailureProvider())
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(topic(store)["id"]))["id"])
        assert run["status"] == "completed_with_warnings"
        feedback = seen[-1]["last_tool_result"]
        assert feedback["code"] == ("ReaderError" if failure == "read" else "invalid_evidence")
        assert feedback["message"]
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_action,expected", [
    ({"tool": "execute_secret", "arguments": {"secret": "never-reflect-me"}}, "invalid_action"),
    ({"tool": "read_source", "arguments": {"candidate_id": "unknown"}}, "invalid_candidate"),
    ({"tool": "search_sources", "arguments": {"query": "test", "limit": 1}}, "unsafe_search_url"),
])
async def test_guardrail_feedback_reaches_next_action_for_correction(tmp_path, bad_action, expected):
    from topicwatch.providers.protocol import build_context

    seen = []

    class CorrectingProvider(SyntheticProvider):
        async def action(self, context):
            seen.append(json.loads(build_context(context, 20000)[0]))
            if len(seen) == 1:
                return bad_action
            return {"tool": "finish_run", "arguments": {"reason": "Corrected after feedback"}}

        async def search(self, query, limit, allowed_domains):
            return [{"url": "http://127.0.0.1/private"}]

    store = Store(tmp_path)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), CorrectingProvider())
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(topic(store)["id"]))["id"])
        assert run["status"] == "completed"
        assert seen[1]["last_tool_result"]["code"] == expected
        assert run["last_tool_result"]["code"] == expected
        assert "never-reflect-me" not in json.dumps([seen, run])
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_repeating_lookup_is_bounded_by_no_progress(tmp_path):
    class RepeatingProvider(SyntheticProvider):
        async def action(self, context):
            return {"tool": "lookup_library", "arguments": {"query": "nothing"}}

    store = Store(tmp_path)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path, max_no_progress=2), RepeatingProvider())
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(topic(store)["id"]))["id"])
        assert run["status"] == "completed_with_warnings"
        assert run["budget"]["model_calls"] == 3
        assert run["budget"]["no_progress"] == 2
        assert run["library_lookup"]["results"] == []
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_lookup_returns_matching_summary_beyond_default_window_and_counts_as_progress(tmp_path):
    from topicwatch.providers.protocol import build_context

    store = Store(tmp_path)
    t = topic(store)
    await seed_library(store, t, 21)
    seen = []

    class LookupProvider(SyntheticProvider):
        async def action(self, context):
            seen.append(json.loads(build_context(context, 20000)[0]))
            if len(seen) == 1:
                return {"tool": "lookup_library", "arguments": {"query": "number 20"}}
            return {"tool": "finish_run", "arguments": {"reason": "Lookup reviewed"}}

    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path, max_no_progress=1), LookupProvider())
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["status"] == "completed"
        assert len(seen) == 2
        lookup = Store(tmp_path).get_run(run["id"])["library_lookup"]
        assert lookup["query"] == "number 20"
        assert len(lookup["results"]) == 1
        assert "number 20" in seen[1]["library"][0]["summary"][0]
        assert seen[1]["library_lookup"]["query"] == "number 20"
        assert seen[1]["last_tool_result"]["tool"] == "lookup_library"
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type,stage", [
    (error, stage) for error in (ProviderError, ReaderError, ConfigurationError, ValueError)
    for stage in ("action", "search", "read") if (error, stage) != (ValueError, "search")
])
async def test_failure_diagnostics_keep_only_safe_redacted_messages(tmp_path, error_type, stage):
    secret = "synthetic-key-do-not-persist"
    message = "Service rejected request " + secret + "\n" + "x" * 2000
    provider = SyntheticProvider()

    async def fail(*args):
        raise error_type(message)

    setattr(provider, stage, fail)
    store = Store(tmp_path)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path, llm_api_key=secret), provider)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(topic(store)["id"]))["id"])
        events = store.list_events(run["id"])
        failures = [e for e in events if e["type"] in {"read_failed", "run_failed"}]
        assert len(failures) == 1
        diagnostic = failures[0]["payload"]
        assert diagnostic["code"] == error_type.__name__
        if error_type is ValueError:
            assert diagnostic["message"] == ""
        else:
            assert "Service rejected request [REDACTED]" in diagnostic["message"]
            assert len(diagnostic["message"]) <= 500
        persisted = json.dumps([Store(tmp_path).get_run(run["id"]), events,
                                store.list_candidates(run["id"]), store.get_results(run["id"])])
        assert secret not in persisted
        if error_type is ValueError:
            assert "Service rejected request" not in persisted
        elif stage == "read":
            assert diagnostic["message"] in store.list_candidates(run["id"])[0]["reason"]
        else:
            assert diagnostic["message"] in run["stop_reason"]
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_restart_finishes_persisted_cancel_without_replaying_pending_archive(tmp_path, monkeypatch):
    store = Store(tmp_path)
    t = topic(store)
    settings = Settings(mode="fixture", data_dir=tmp_path)
    runtime = Runtime(store, settings, SyntheticProvider())
    original = store.write_artifact

    def fail_archive(relative, text):
        if "/notes/" in relative:
            raise OSError("Synthetic archive crash")
        return original(relative, text)

    monkeypatch.setattr(store, "write_artifact", fail_archive)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["status"] == "interrupted"
    finally:
        await runtime.close()
    store.event(run["id"], "cancel_requested")
    store.update_run(run["id"], status="stopping", stop_reason="User cancelled")
    reopened = Store(tmp_path)
    restarted = Runtime(reopened, settings, SyntheticProvider())
    await restarted.start()
    try:
        result = reopened.get_run(run["id"])
        assert result["status"] == "cancelled"
        assert result["counters"]["new"] == 0
        assert reopened.list_documents(t["id"]) == []
        assert reopened.get_results(run["id"])["status"] == "cancelled"
        with pytest.raises(RuntimeError, match="Only interrupted"):
            await restarted.resume(run["id"])
    finally:
        await restarted.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,queued_mode", [("fixture", "live"), ("live", "fixture")])
@pytest.mark.parametrize("startup", [True, False])
async def test_wrong_mode_queue_never_constructs_provider(tmp_path, monkeypatch, mode, queued_mode, startup):
    import topicwatch.providers

    calls = []

    def forbidden(settings):
        calls.append(settings.mode)
        raise AssertionError("Wrong-mode provider construction")

    monkeypatch.setattr(topicwatch.providers, "create_provider", forbidden)
    store = Store(tmp_path)
    run = store.create_run(topic(store)["id"], queued_mode)
    runtime = Runtime(store, Settings(mode=mode, data_dir=tmp_path))
    try:
        if startup:
            await runtime.start()
            # Must quarantine before scheduling, not merely fail later in a worker.
            assert store.get_run(run["id"])["status"] == "interrupted"
        else:
            await runtime._execute(run["id"])
        result = store.get_run(run["id"])
        assert result["status"] == "interrupted"
        assert "mode" in result["stop_reason"].lower()
        assert result["budget"]["model_calls"] == 0
        assert not calls
        assert store.list_documents(run["topic_id"]) == []
        assert store.get_results(run["id"])["status"] == "interrupted"
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_cancel_between_task_creation_and_entry_is_terminal(tmp_path):
    store = Store(tmp_path)
    t = topic(store)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), SyntheticProvider())
    await runtime.start()
    try:
        run = await runtime.enqueue(t["id"])
        await asyncio.sleep(0)
        assert runtime._active_id == run["id"]
        assert store.get_run(run["id"])["status"] == "queued"
        cancelled = await runtime.cancel(run["id"])
        assert cancelled["status"] == "cancelled"
        assert cancelled["ended_at"]
        assert store.get_results(run["id"])["status"] == "cancelled"
        assert cancelled["budget"]["model_calls"] == 0
        events = store.list_events(run["id"])
        assert len([e for e in events if e["type"] == "run_finished"]) == 1
        assert (await runtime.cancel(run["id"]))["status"] == "cancelled"
        next_run = await runtime.enqueue(t["id"])
        assert (await runtime.wait(next_run["id"]))["status"] == "completed"
    finally:
        await runtime.close()
