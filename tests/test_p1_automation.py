"""Automation contracts use a real Store and Runtime with explicit local fixtures."""
import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from test_core import SyntheticProvider, topic

from topicwatch.config import Settings
from topicwatch.runtime import Runtime
from topicwatch.store import Store


class Clock:
    def __init__(self):
        self.value = datetime(2026, 11, 30, 12, tzinfo=UTC)

    def __call__(self):
        return self.value


def setup(tmp_path, **kwargs):
    from topicwatch.automation import Automation

    store = Store(tmp_path)
    settings = Settings(mode="fixture", data_dir=tmp_path)
    runtime = Runtime(store, settings, SyntheticProvider())
    clock = Clock()
    automation = Automation(store, runtime, settings, clock=clock, **kwargs)
    return store, runtime, clock, automation, topic(store)["id"]


def test_schedule_defaults_and_persistence_without_schema_upgrade(tmp_path):
    store, runtime, clock, automation, topic_id = setup(tmp_path)
    with store.connection() as db:
        schema_version = db.execute("PRAGMA user_version").fetchone()[0]
    assert automation.get_schedule(topic_id) == {
        "topic_id": topic_id, "enabled": False, "interval_minutes": 1440,
        "check_links": False, "next_run_at": None, "last_run_id": None, "last_error": None,
    }
    saved = automation.set_schedule(topic_id, {"enabled": True, "interval_minutes": 15})
    assert saved["next_run_at"] == "2026-11-30T12:15:00+00:00"
    from topicwatch.automation import Automation
    reopened = Automation(Store(tmp_path), runtime, runtime.settings, clock=clock)
    assert reopened.get_schedule(topic_id) == saved
    with store.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == schema_version
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("payload", [
    {"enabled": "true"}, {"enabled": 1}, {"check_links": 0},
    {"interval_minutes": True}, {"interval_minutes": 14}, {"interval_minutes": 525601},
    {"interval_minutes": 15.5}, {"interval_minutes": "15"},
    {"next_run_at": "2026-11-30T12:00:00"}, {"next_run_at": "2026-11-30"},
    {"next_run_at": "2026-11-30T12:00:00+08:00"}, {"next_run_at": "not a date"},
    {"next_run_at": 1}, {"last_run_id": "invented"}, {"unexpected": True}, [],
])
def test_schedule_rejects_invalid_payload_without_mutation(tmp_path, payload):
    _, _, _, automation, topic_id = setup(tmp_path)
    before = automation.get_schedule(topic_id)
    with pytest.raises(ValueError):
        automation.set_schedule(topic_id, payload)
    assert automation.get_schedule(topic_id) == before


def test_schedule_utc_normalization_and_topic_ownership(tmp_path):
    _, _, _, automation, topic_id = setup(tmp_path)
    result = automation.set_schedule(topic_id, {
        "enabled": True, "interval_minutes": 525600, "check_links": True,
        "next_run_at": "2026-11-30T12:00:00Z",
    })
    assert result["next_run_at"] == "2026-11-30T12:00:00+00:00"
    assert result["check_links"] is True
    with pytest.raises(KeyError):
        automation.get_schedule("missing")
    with pytest.raises(KeyError):
        automation.set_schedule("missing", {"enabled": True})


async def test_due_schedule_enqueues_once_through_runtime_and_coalesces_missed_periods(tmp_path):
    store, runtime, clock, automation, topic_id = setup(tmp_path)
    automation.set_schedule(topic_id, {
        "enabled": True, "interval_minutes": 15, "next_run_at": "2026-01-01T00:00:00Z",
    })
    await automation.tick()
    assert store.list_runs(topic_id) == []  # Runtime must own its lock before dispatch.
    await runtime.start()
    try:
        await asyncio.gather(automation.tick(), automation.tick())
        runs = store.list_runs(topic_id)
        assert len(runs) == 1
        assert runs[0]["budget"]["limits"] == runtime.settings.budget_limits()
        schedule = automation.get_schedule(topic_id)
        assert schedule["last_run_id"] == runs[0]["id"]
        assert schedule["next_run_at"] == "2026-11-30T12:15:00+00:00"
        assert (await runtime.wait(runs[0]["id"]))["status"] == "completed"
        await automation.tick()
        assert len(store.list_runs(topic_id)) == 1
        clock.value += timedelta(minutes=15)
        await automation.tick()
        assert len(store.list_runs(topic_id)) == 2
        await runtime.wait(automation.get_schedule(topic_id)["last_run_id"])
    finally:
        await runtime.close()


async def test_restart_after_enqueue_before_acknowledgement_reuses_durable_key(tmp_path, monkeypatch):
    from topicwatch.automation import Automation

    store, runtime, clock, automation, topic_id = setup(tmp_path)
    automation.set_schedule(topic_id, {"enabled": True, "next_run_at": clock().isoformat()})
    original_enqueue = runtime.enqueue

    async def interrupted_enqueue(topic_id, idempotency_key=None):
        await original_enqueue(topic_id, idempotency_key)
        raise asyncio.CancelledError

    monkeypatch.setattr(runtime, "enqueue", interrupted_enqueue)
    await runtime.start()
    try:
        with pytest.raises(asyncio.CancelledError):
            await automation.tick()
        first = store.list_runs(topic_id)[0]
        await runtime.wait(first["id"])
    finally:
        await runtime.close()
    reopened_store = Store(tmp_path)
    restarted = Runtime(reopened_store, runtime.settings, SyntheticProvider())
    replacement = Automation(reopened_store, restarted, runtime.settings, clock=clock)
    await restarted.start()
    try:
        await asyncio.gather(replacement.tick(), replacement.tick())
        assert [r["id"] for r in store.list_runs(topic_id)] == [first["id"]]
        assert replacement.get_schedule(topic_id)["last_run_id"] == first["id"]
        with store.connection() as db:
            key = db.execute("SELECT idempotency_key FROM runs WHERE id=?", (first["id"],)).fetchone()[0]
        assert key.startswith("p1-automation:")
    finally:
        await restarted.close()


@pytest.mark.parametrize("status", ["queued", "running", "stopping", "interrupted"])
async def test_active_topic_is_skipped_without_blocking_other_due_topics(tmp_path, status):
    store, runtime, clock, automation, topic_id = setup(tmp_path)
    other_id = topic(store)["id"]
    await runtime.start()
    try:
        active = store.create_run(topic_id, "fixture")
        store.update_run(active["id"], status=status)
        for identifier in (topic_id, other_id):
            automation.set_schedule(identifier, {"enabled": True, "next_run_at": clock().isoformat()})
        await automation.tick()
        await automation.tick()
        assert len(store.list_runs(topic_id)) == 1
        assert len(store.list_runs(other_id)) == 1
        assert automation.get_schedule(topic_id)["next_run_at"] > clock().isoformat()
        assert automation.get_schedule(topic_id)["last_error"] is None
    finally:
        await runtime.close()


async def test_link_callback_failure_is_redacted_and_next_period_still_runs(tmp_path):
    calls = []

    async def check_links(identifier):
        calls.append(identifier)
        raise ValueError("api_key=secret https://private.invalid/path")

    store, runtime, clock, automation, topic_id = setup(tmp_path, check_links=check_links)
    automation.set_schedule(topic_id, {
        "enabled": True, "interval_minutes": 15, "check_links": True, "next_run_at": clock().isoformat(),
    })
    await runtime.start()
    try:
        await automation.tick()
        assert calls == [topic_id]
        schedule = automation.get_schedule(topic_id)
        assert schedule["last_error"] == "ValueError"
        await runtime.wait(schedule["last_run_id"])
        clock.value += timedelta(minutes=15)
        await automation.tick()
        assert calls == [topic_id, topic_id]
        assert len(store.list_runs(topic_id)) == 2
        await runtime.wait(automation.get_schedule(topic_id)["last_run_id"])
        automation.set_schedule(topic_id, {"check_links": False})
        clock.value += timedelta(minutes=15)
        await automation.tick()
        assert calls == [topic_id, topic_id]
        assert automation.get_schedule(topic_id)["last_error"] is None
    finally:
        await runtime.close()


async def test_background_lifecycle_waits_for_runtime_and_close_is_final(tmp_path):
    store, runtime, clock, automation, topic_id = setup(tmp_path)
    automation.set_schedule(topic_id, {"enabled": True, "next_run_at": clock().isoformat()})
    automation.POLL_SECONDS = 0.01
    await automation.start()
    await automation.start()
    try:
        await asyncio.sleep(0.03)
        assert store.list_runs(topic_id) == []
        await runtime.start()
        async with asyncio.timeout(2):
            while not store.list_runs(topic_id):
                await asyncio.sleep(0.01)
        await runtime.wait(automation.get_schedule(topic_id)["last_run_id"])
        await automation.close()
        await automation.close()
        clock.value += timedelta(days=2)
        await automation.tick()
        await asyncio.sleep(0.03)
        assert len(store.list_runs(topic_id)) == 1
        with pytest.raises(RuntimeError):
            await automation.start()
    finally:
        await automation.close()
        await runtime.close()


@pytest.mark.parametrize("background", [False, True])
async def test_close_cancels_inflight_callback_and_rejects_late_work(tmp_path, background):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def late_callback(_):
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            pass  # A callback delivering an error despite cancellation must not write it.
        raise ValueError("late secret")

    store, runtime, clock, automation, topic_id = setup(tmp_path, check_links=late_callback)
    other_id = topic(store)["id"]
    automation.set_schedule(topic_id, {
        "enabled": True, "check_links": True, "next_run_at": "2026-01-01T00:00:00Z",
    })
    automation.set_schedule(other_id, {"enabled": True, "next_run_at": clock().isoformat()})
    await runtime.start()
    task = None
    try:
        if background:
            await automation.start()
        else:
            task = asyncio.create_task(automation.tick())
        await asyncio.wait_for(entered.wait(), 2)
        await automation.close()
        if task:
            assert task.done()
        assert store.list_runs(other_id) == []
        assert automation.get_schedule(topic_id)["last_error"] is None
        await automation.tick()
        assert store.list_runs(other_id) == []
    finally:
        release.set()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        await automation.close()
        await runtime.close()


def test_reminder_due_and_acknowledgement_survive_restart_and_enforce_ownership(tmp_path):
    from topicwatch.automation import Automation

    store, runtime, clock, automation, topic_id = setup(tmp_path)
    other_id = topic(store)["id"]
    reminder = automation.add_reminder(topic_id, {
        "title": "阅读资料", "due_at": "2026-11-30T12:01:00Z",
    })
    assert reminder["title"] == "阅读资料"
    assert reminder["due"] is False
    assert reminder["acknowledged"] is False
    assert reminder["acknowledged_at"] is None
    clock.value += timedelta(minutes=1)
    reopened = Automation(Store(tmp_path), runtime, runtime.settings, clock=clock)
    assert reopened.list_reminders(topic_id)[0]["due"] is True
    assert reopened.list_reminders(other_id) == []
    with pytest.raises(KeyError):
        reopened.acknowledge(other_id, reminder["id"])
    acknowledged = reopened.acknowledge(topic_id, reminder["id"])
    assert acknowledged["acknowledged"] is True
    assert acknowledged["due"] is False
    assert acknowledged["acknowledged_at"] == clock().isoformat()
    clock.value += timedelta(minutes=1)
    assert reopened.acknowledge(topic_id, reminder["id"]) == acknowledged
    again = Automation(Store(tmp_path), runtime, runtime.settings, clock=clock)
    assert again.list_reminders(topic_id) == [acknowledged]
    assert store.list_runs(topic_id) == []
    with pytest.raises(KeyError):
        again.list_reminders("missing")
    with pytest.raises(KeyError):
        again.add_reminder("missing", {"title": "Read", "due_at": clock().isoformat()})
    with pytest.raises(KeyError):
        again.acknowledge(topic_id, "missing")


@pytest.mark.parametrize("payload", [
    {}, [], {"title": "valid"}, {"due_at": "2026-11-30T12:00:00Z"},
    {"title": "", "due_at": "2026-11-30T12:00:00Z"},
    {"title": "  ", "due_at": "2026-11-30T12:00:00Z"},
    {"title": "x" * 201, "due_at": "2026-11-30T12:00:00Z"},
    {"title": 1, "due_at": "2026-11-30T12:00:00Z"},
    {"title": "valid", "due_at": "2026-11-30T12:00:00"},
    {"title": "valid", "due_at": "2026-11-30T12:00:00+08:00"},
    {"title": "valid", "due_at": None},
    {"title": "valid", "due_at": "2026-11-30T12:00:00Z", "acknowledged": True},
])
def test_invalid_reminders_are_rejected_without_mutation(tmp_path, payload):
    _, _, _, automation, topic_id = setup(tmp_path)
    with pytest.raises(ValueError):
        automation.add_reminder(topic_id, payload)
    assert automation.list_reminders(topic_id) == []


def test_reminder_redacts_settings_keys_before_persistence(tmp_path):
    store, runtime, clock, automation, topic_id = setup(tmp_path)
    runtime.settings.llm_api_key = "model-key-test"
    runtime.settings.search_api_key = "search-key-test"
    reminder = automation.add_reminder(topic_id, {
        "title": "Read model-key-test/search-key-test", "due_at": clock().isoformat(),
    })
    assert reminder["title"] == "Read [REDACTED]/[REDACTED]"
    with store.connection() as db:
        title = db.execute("SELECT title FROM p1_automation_reminders WHERE id=?",
                           (reminder["id"],)).fetchone()[0]
    assert title == reminder["title"]


async def test_callback_budget_allows_more_than_five_seconds_and_tick_handles_one_topic(tmp_path):
    completed = []

    async def checker(identifier):
        await asyncio.sleep(5.05)
        completed.append(identifier)

    store, runtime, clock, automation, topic_id = setup(tmp_path, check_links=checker)
    other_id = topic(store)["id"]
    automation.set_schedule(topic_id, {
        "enabled": True, "check_links": True, "next_run_at": "2026-01-01T00:00:00Z",
    })
    automation.set_schedule(other_id, {"enabled": True, "next_run_at": clock().isoformat()})
    await runtime.start()
    try:
        await asyncio.wait_for(automation.tick(), 8)
        assert completed == [topic_id]
        assert automation.LINK_TIMEOUT_SECONDS == 65
        assert automation.get_schedule(topic_id)["last_error"] is None
        assert store.list_runs(other_id) == []
        await automation.tick()
        assert len(store.list_runs(other_id)) == 1
    finally:
        await automation.close()
        await runtime.close()


async def test_enqueue_failure_is_redacted_and_retries_same_key_without_starving_topics(tmp_path, monkeypatch):
    store, runtime, clock, automation, topic_id = setup(tmp_path)
    other_id = topic(store)["id"]
    automation.set_schedule(topic_id, {"enabled": True, "next_run_at": "2026-01-01T00:00:00Z"})
    automation.set_schedule(other_id, {"enabled": True, "next_run_at": clock().isoformat()})
    original = runtime.enqueue
    keys = []

    async def fails_once(identifier, idempotency_key=None):
        if identifier == topic_id:
            keys.append(idempotency_key)
            run = await original(identifier, idempotency_key)
            if len(keys) == 1:
                raise OSError("secret transport details")
            return run
        return await original(identifier, idempotency_key)

    monkeypatch.setattr(runtime, "enqueue", fails_once)
    await runtime.start()
    try:
        await automation.tick()
        assert automation.get_schedule(topic_id)["last_error"] == "OSError"
        await runtime.wait(store.list_runs(topic_id)[0]["id"])
        await automation.tick()
        assert len(store.list_runs(other_id)) == 1
        clock.value += timedelta(seconds=30)
        await automation.tick()
        assert keys[0] == keys[1]
        assert len(store.list_runs(topic_id)) == 1
        assert automation.get_schedule(topic_id)["last_error"] is None
    finally:
        await automation.close()
        await runtime.close()


async def test_overlapping_tick_returns_without_waiting_for_callback(tmp_path):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def checker(_):
        entered.set()
        await release.wait()

    store, runtime, clock, automation, topic_id = setup(tmp_path, check_links=checker)
    automation.set_schedule(topic_id, {
        "enabled": True, "check_links": True, "next_run_at": clock().isoformat(),
    })
    await runtime.start()
    first = asyncio.create_task(automation.tick())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(automation.tick(), 0.05)
        assert len(store.list_runs(topic_id)) == 1
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
        await automation.close()
        await runtime.close()


@pytest.mark.parametrize("state", ["disabled", "runtime_closing", "runtime_closed"])
async def test_disabled_or_stopped_runtime_does_not_dispatch(tmp_path, state):
    store, runtime, clock, automation, topic_id = setup(tmp_path)
    automation.set_schedule(topic_id, {"enabled": True, "next_run_at": clock().isoformat()})
    await runtime.start()
    try:
        if state == "disabled":
            automation.set_schedule(topic_id, {"enabled": False})
        elif state == "runtime_closing":
            runtime._closing = True
        else:
            await runtime.close()
        await automation.tick()
        assert store.list_runs(topic_id) == []
    finally:
        await automation.close()
        await runtime.close()


async def test_disable_during_callback_drops_late_error_and_future_ticks(tmp_path):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def checker(_):
        entered.set()
        await release.wait()
        raise ValueError("late error")

    store, runtime, clock, automation, topic_id = setup(tmp_path, check_links=checker)
    automation.set_schedule(topic_id, {
        "enabled": True, "check_links": True, "next_run_at": clock().isoformat(),
    })
    await runtime.start()
    task = asyncio.create_task(automation.tick())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        automation.set_schedule(topic_id, {"enabled": False})
        release.set()
        await task
        assert automation.get_schedule(topic_id)["last_error"] is None
        clock.value += timedelta(days=7)
        await automation.tick()
        assert len(store.list_runs(topic_id)) == 1
    finally:
        release.set()
        await automation.close()
        await runtime.close()


async def test_two_instances_share_durable_dispatch_identity(tmp_path):
    from topicwatch.automation import Automation

    store, runtime, clock, automation, topic_id = setup(tmp_path)
    other = Automation(Store(tmp_path), runtime, runtime.settings, clock=clock)
    automation.set_schedule(topic_id, {"enabled": True, "next_run_at": clock().isoformat()})
    await runtime.start()
    try:
        await asyncio.gather(automation.tick(), other.tick())
        assert len(store.list_runs(topic_id)) == 1
        assert automation.get_schedule(topic_id)["last_run_id"] == other.get_schedule(topic_id)["last_run_id"]
    finally:
        await automation.close()
        await other.close()
        await runtime.close()


async def test_slow_callback_times_out_and_other_topics_continue(tmp_path):
    entered = []

    async def slow_callback(identifier):
        entered.append(identifier)
        await asyncio.Event().wait()

    store, runtime, clock, automation, topic_id = setup(tmp_path, check_links=slow_callback)
    automation.LINK_TIMEOUT_SECONDS = 0.01
    other_id = topic(store)["id"]
    automation.set_schedule(topic_id, {
        "enabled": True, "check_links": True, "next_run_at": "2026-01-01T00:00:00Z",
    })
    automation.set_schedule(other_id, {"enabled": True, "next_run_at": clock().isoformat()})
    await runtime.start()
    try:
        await asyncio.wait_for(automation.tick(), 1)
        assert entered == [topic_id]
        assert automation.get_schedule(topic_id)["last_error"] == "TimeoutError"
        await automation.tick()
        assert len(store.list_runs(other_id)) == 1
    finally:
        await automation.close()
        await runtime.close()
