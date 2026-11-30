"""SR-09: real transport attempts stay visible to SR-07 budgets and cancellation."""

import asyncio
import json

import httpcore
import httpx
import pytest
from test_core import SyntheticProvider, topic
from test_providers_live import live_settings

from topicwatch.config import ConfigurationError, Settings
from topicwatch.providers.live import LiveProvider, ProviderError
from topicwatch.reader import Reader, ReaderError
from topicwatch.runtime import Runtime
from topicwatch.security.urls import UnsafeURL
from topicwatch.store import Store


@pytest.mark.parametrize("stage", ["search", "read"])
@pytest.mark.parametrize("status", [408, 429, 502, 503, 504])
async def test_transient_http_errors_are_typed_safe_single_attempt(stage, status):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(status, text="raw-secret https://private.example/?key=secret")

    transport = httpx.MockTransport(respond)
    client = (LiveProvider(live_settings(), transport=transport) if stage == "search"
              else Reader(transport=transport))
    try:
        with pytest.raises((ProviderError, ReaderError)) as caught:
            if stage == "search":
                await client.search("research", 1, [])
            else:
                await client.read("https://example.org/article")
        assert type(caught.value).__name__ == ("TransientProviderError" if stage == "search"
                                               else "TransientReaderError")
        assert caught.value.code == f"http_{status}"
        assert str(status) in str(caught.value)
        assert "raw-secret" not in str(caught.value)
        assert "https://" not in str(caught.value)
        assert len(requests) == 1
    finally:
        await client.aclose()


@pytest.mark.parametrize("stage", ["search", "read"])
@pytest.mark.parametrize("failure,code", [
    (httpx.ReadTimeout, "timeout"), (httpcore.ConnectTimeout, "timeout"), (TimeoutError, "timeout"),
    (httpx.ConnectError, "transport"), (httpcore.ReadError, "transport"),
    (httpx.RemoteProtocolError, "transport"), (httpcore.RemoteProtocolError, "transport"),
])
async def test_temporary_transport_errors_are_typed_without_hidden_retries(stage, failure, code):
    requests = []

    def respond(request):
        requests.append(request)
        raise failure("Authorization: Bearer raw-secret https://private.example/?key=secret")

    transport = httpx.MockTransport(respond)
    client = (LiveProvider(live_settings(), transport=transport) if stage == "search"
              else Reader(transport=transport))
    try:
        with pytest.raises((ProviderError, ReaderError)) as caught:
            if stage == "search":
                await client.search("research", 1, [])
            else:
                await client.read("https://example.org/article")
        assert type(caught.value).__name__.startswith("Transient")
        assert caught.value.code == code
        assert "raw-secret" not in str(caught.value)
        assert "https://" not in str(caught.value)
        assert len(requests) == 1
    finally:
        await client.aclose()


def transport_runtime(tmp_path, stage, respond, **settings):
    """Exercise real provider/reader parsing with isolated HTTP, real store/runtime."""
    transport = httpx.MockTransport(respond)
    live = LiveProvider(live_settings(), transport=transport, reader=Reader(transport=transport))
    provider = SyntheticProvider()
    setattr(provider, stage, getattr(live, stage))
    provider.aclose = live.aclose
    store = Store(tmp_path)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path, **settings), provider)
    return runtime, store, topic(store)


def success_response(stage):
    if stage == "action":
        action = {"tool": "finish_run", "arguments": {"reason": "Done"}}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(action)}}]})
    if stage == "search":
        return httpx.Response(200, json={"results": [{"url": "https://example.org/study",
                              "title": "Synthetic study", "content": "Synthetic fixture"}]})
    return httpx.Response(200, headers={"content-type": "text/plain"}, text=SyntheticProvider().body)


@pytest.mark.parametrize("stage", ["search", "read"])
@pytest.mark.parametrize("header,expected", [(None, None), ("0", 0), ("2", 2), ("5", 5),
    ("6", None), ("9999999999999999999999", None), ("-1", None), ("nan", None),
    ("inf", None), ("0.1", None), ("Bearer raw-secret", None), ("Wed, 21 Oct 2015 07:28:00 GMT", None)])
async def test_retry_after_accepts_only_bounded_delta_seconds(stage, header, expected):
    headers = {} if header is None else {"Retry-After": header}
    transport = httpx.MockTransport(lambda request: httpx.Response(429, headers=headers))
    client = (LiveProvider(live_settings(), transport=transport) if stage == "search"
              else Reader(transport=transport))
    try:
        with pytest.raises((ProviderError, ReaderError)) as caught:
            if stage == "search":
                await client.search("research", 1, [])
            else:
                await client.read("https://example.org/article")
        assert caught.value.retry_after == expected
        assert "raw-secret" not in str(caught.value)
    finally:
        await client.aclose()


async def test_runtime_honors_bounded_retry_after_without_logging_header(tmp_path):
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "1", "Authorization": "raw-secret"})
        return success_response("action")

    runtime, store, t = transport_runtime(tmp_path, "action", respond)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["status"] == "completed"
        assert run["budget"]["elapsed_seconds"] >= 1
        retries = tool_events(store, run["id"], "call_retry", "model_calls")
        assert retries == [{"call_id": "model_calls-1", "tool": "model_calls", "code": "http_429",
                            "retry": 1, "delay_seconds": 1}]
        assert "raw-secret" not in json.dumps(store.list_events(run["id"]))
    finally:
        await runtime.close()


@pytest.mark.parametrize("stage", ["action", "search", "read"])
@pytest.mark.parametrize("status", [401, 403, 404, 500])
async def test_permanent_http_errors_never_retry(tmp_path, stage, status):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(status, text="raw-secret", headers={"Retry-After": "1"})

    runtime, store, t = transport_runtime(tmp_path, stage, respond)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert len(requests) == 1
        assert not any(e["type"] == "call_retry" for e in store.list_events(run["id"]))
        assert store.list_documents(t["id"]) == []
    finally:
        await runtime.close()


@pytest.mark.parametrize("stage,response", [
    ("action", httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})),
    ("search", httpx.Response(200, text='{"results":[],"results":[]}')),
    ("search", httpx.Response(200, json={"results": ["wrong schema"]})),
    ("read", httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"bad PDF")),
    ("read", httpx.Response(200, headers={"content-type": "text/html"},
                            text="<h1>Access denied</h1><p>You do not have permission</p>")),
])
async def test_invalid_schema_content_and_pdf_never_retry(tmp_path, stage, response):
    requests = []

    def respond(request):
        requests.append(request)
        return response

    runtime, store, t = transport_runtime(tmp_path, stage, respond)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert len(requests) == 1
        assert not any(e["type"] == "call_retry" for e in store.list_events(run["id"]))
        assert store.list_documents(t["id"]) == []
    finally:
        await runtime.close()


@pytest.mark.parametrize("failure", [ConfigurationError, ProviderError, ReaderError, UnsafeURL,
                                     ValueError, RuntimeError, TimeoutError, httpx.LocalProtocolError])
async def test_unknown_or_permanent_error_is_one_runtime_attempt(tmp_path, failure):
    import time

    calls = []

    async def fail():
        calls.append(True)
        raise failure("invalid configuration or untrusted content")

    store = Store(tmp_path)
    settings = Settings(mode="fixture", data_dir=tmp_path)
    runtime = Runtime(store, settings, SyntheticProvider())
    run = store.create_run(topic(store)["id"], "fixture")
    budget = run["budget"] | {"limits": settings.budget_limits()}
    store.update_run(run["id"], status="running", budget=budget)
    runtime._last_tick = time.monotonic()
    with pytest.raises(failure):
        await runtime._call(run["id"], "model_calls", fail)
    assert len(calls) == store.get_run(run["id"])["budget"]["model_calls"] == 1
    assert not tool_events(store, run["id"], "call_retry", "model_calls")
    assert len(tool_events(store, run["id"], "call_finished", "model_calls")) == 1


async def test_interrupted_backoff_resume_preserves_attempt_budget(tmp_path):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(503)

    runtime, store, t = transport_runtime(tmp_path, "read", respond, max_read_calls=2)
    await runtime.start()
    run = await runtime.enqueue(t["id"])
    try:
        await wait_for_retry(store, run["id"])
    finally:
        await runtime.close()
    interrupted = store.get_run(run["id"])
    assert interrupted["status"] == "interrupted"
    assert interrupted["budget"]["read_calls"] == 1

    reader = Reader(transport=httpx.MockTransport(respond))
    provider = SyntheticProvider()
    provider.read = reader.read
    provider.aclose = reader.aclose
    reopened = Store(tmp_path)
    restarted = Runtime(reopened, runtime.settings, provider)
    await restarted.start()
    try:
        await restarted.resume(run["id"])
        result = await restarted.wait(run["id"])
        assert result["status"] == "completed_with_warnings"
        assert result["stop_reason"] == "read_calls budget exhausted"
        assert len(requests) == result["budget"]["read_calls"] == 2
        assert result["budget"]["elapsed_seconds"] >= interrupted["budget"]["elapsed_seconds"]
        assert result["counters"]["pending"] == 1
        assert reopened.list_documents(t["id"]) == []
        assert [e["call_id"] for e in tool_events(reopened, run["id"], "call_started", "read_calls")] == [
            "read_calls-1", "read_calls-2"]
    finally:
        await restarted.close()


async def wait_for_retry(store, run_id):
    async with asyncio.timeout(2):
        while not any(e["type"] == "call_retry" for e in store.list_events(run_id)):
            await asyncio.sleep(0.005)


def tool_events(store, run_id, event_type, counter):
    return [event["payload"] for event in store.list_events(run_id)
            if event["type"] == event_type and event["payload"].get("tool") == counter]


@pytest.mark.parametrize("stage,counter", [("action", "model_calls"), ("search", "search_calls"),
                                           ("read", "read_calls")])
@pytest.mark.parametrize("failures", [1, 2, 3])
async def test_retries_account_every_real_attempt_and_stop_after_three(tmp_path, stage, counter, failures):
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) <= failures:
            return httpx.Response(503, text="raw-secret", headers={"x-secret": "never-log"})
        return success_response(stage)

    runtime, store, t = transport_runtime(tmp_path, stage, respond)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        attempts = min(failures + 1, 3)
        assert len(requests) == attempts
        assert run["budget"][counter] == attempts
        started = tool_events(store, run["id"], "call_started", counter)
        finished = tool_events(store, run["id"], "call_finished", counter)
        retries = tool_events(store, run["id"], "call_retry", counter)
        assert [e["call_id"] for e in started] == [f"{counter}-{i}" for i in range(1, attempts + 1)]
        assert [e["call_id"] for e in finished] == [e["call_id"] for e in started]
        assert [e["succeeded"] for e in finished] == [False] * min(failures, 3) + ([True] if failures < 3 else [])
        assert len(retries) == attempts - 1
        assert [e["retry"] for e in retries] == list(range(1, attempts))
        assert all(e["code"] == "http_503" and 0 < e["delay_seconds"] <= 5 for e in retries)
        assert "raw-secret" not in json.dumps(store.list_events(run["id"]))
        if failures < 3:
            assert run["status"] == "completed"
            if stage != "action":
                assert run["counters"]["new"] == 1
        else:
            assert run["status"] == ("completed_with_warnings" if stage == "read" else "failed")
            assert store.list_documents(t["id"]) == []
    finally:
        await runtime.close()


@pytest.mark.parametrize("stage,counter", [("action", "model_calls"), ("search", "search_calls"),
                                           ("read", "read_calls")])
@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_attempt_budget_wins_even_on_final_retry(tmp_path, stage, counter, limit):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(503)

    runtime, store, t = transport_runtime(tmp_path, stage, respond, **{"max_" + counter: limit})
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["status"] == "completed_with_warnings"
        assert run["stop_reason"] == counter + " budget exhausted"
        assert len(requests) == run["budget"][counter] == limit
        assert len(tool_events(store, run["id"], "call_retry", counter)) == limit - 1
        assert store.list_documents(t["id"]) == []
        if stage == "read":
            assert run["counters"]["pending"] == 1
            assert run["counters"]["failed"] == 0
    finally:
        await runtime.close()


@pytest.mark.parametrize("stop", ["cancel", "timeout", "close"])
async def test_backoff_is_cancellable_and_never_archives_after_stop(tmp_path, stop):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(503) if len(requests) == 1 else success_response("read")

    runtime, store, t = transport_runtime(tmp_path, "read", respond,
                                        max_seconds=0.2 if stop == "timeout" else 10)
    await runtime.start()
    try:
        queued = await runtime.enqueue(t["id"])
        await wait_for_retry(store, queued["id"])
        if stop == "cancel":
            await runtime.cancel(queued["id"])
        elif stop == "close":
            await runtime.close()
        run = await runtime.wait(queued["id"])
        assert run["status"] == {"cancel": "cancelled", "close": "interrupted",
                                 "timeout": "completed_with_warnings"}[stop]
        assert len(requests) == run["budget"]["read_calls"] == 1
        assert run["counters"]["pending"] == 1
        assert run["counters"]["failed"] == 0
        assert store.list_candidates(run["id"])[0]["document"] is None
        assert store.list_documents(t["id"]) == []
        assert len(tool_events(store, run["id"], "call_finished", "read_calls")) == 1
    finally:
        await runtime.close()


@pytest.mark.parametrize("late_result", ["success", "transient"])
async def test_elapsed_deadline_wins_when_transport_suppresses_cancellation(tmp_path, late_result):
    from topicwatch.reader import TransientReaderError

    provider = SyntheticProvider()
    calls = []

    async def late_read(url):
        calls.append(url)
        if len(calls) == 1:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if late_result == "transient":
                    raise TransientReaderError("timeout") from None
        return await SyntheticProvider.read(provider, url)

    provider.read = late_read
    store = Store(tmp_path)
    t = topic(store)
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path, max_seconds=0.1), provider)
    await runtime.start()
    try:
        run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert run["status"] == "completed_with_warnings"
        assert run["stop_reason"] == "Elapsed time budget exhausted"
        assert len(calls) == run["budget"]["read_calls"] == 1
        assert run["counters"]["pending"] == 1
        assert run["counters"]["failed"] == 0
        assert store.list_candidates(run["id"])[0]["document"] is None
        assert store.list_documents(t["id"]) == []
        assert not tool_events(store, run["id"], "call_retry", "read_calls")
    finally:
        await runtime.close()
