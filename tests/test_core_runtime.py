import asyncio

import pytest
from test_core import SyntheticProvider, topic

from topicwatch.config import Settings
from topicwatch.runtime import Runtime
from topicwatch.store import Store


class SlowProvider(SyntheticProvider):
    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def read(self, url):
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return await super().read(url)


@pytest.mark.asyncio
async def test_cancel_inflight_read_preserves_pending_and_no_late_archive(tmp_path):
    store = Store(tmp_path)
    t = topic(store)
    provider = SlowProvider()
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), provider)
    await runtime.start()
    try:
        run = await runtime.enqueue(t["id"])
        await asyncio.wait_for(provider.entered.wait(), 2)
        cancelled = await runtime.cancel(run["id"])
        assert cancelled["status"] == "cancelled"
        assert provider.cancelled
        assert cancelled["counters"]["pending"] == 1
        assert cancelled["counters"]["failed"] == 0
        assert store.list_documents(t["id"]) == []
        assert (await runtime.cancel(run["id"]))["status"] == "cancelled"
        with pytest.raises(RuntimeError):
            await runtime.resume(run["id"])
        provider.release.set()
        next_run = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert next_run["counters"]["new"] == 1
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_restart_requires_explicit_resume_and_excludes_second_runner(tmp_path):
    store = Store(tmp_path)
    t = topic(store)
    provider = SlowProvider()
    settings = Settings(mode="fixture", data_dir=tmp_path)
    runtime = Runtime(store, settings, provider)
    await runtime.start()
    competitor = Runtime(Store(tmp_path), settings, SyntheticProvider())
    try:
        with pytest.raises(RuntimeError, match="lock|runner"):
            await competitor.start()
        run = await runtime.enqueue(t["id"])
        await asyncio.wait_for(provider.entered.wait(), 2)
        old_seq = store.list_events(run["id"])[-1]["seq"]
    finally:
        await runtime.close()
        await competitor.close()
    assert store.get_run(run["id"])["status"] == "interrupted"
    # Simulate a process which disappeared before it could persist interruption.
    store.update_run(run["id"], status="running")
    restarted = Runtime(Store(tmp_path), settings, SyntheticProvider())
    await restarted.start()
    try:
        assert store.get_run(run["id"])["status"] == "interrupted"
        assert store.list_documents(t["id"]) == []
        resumed = await restarted.resume(run["id"])
        assert resumed["id"] == run["id"]
        result = await restarted.wait(run["id"])
        assert result["status"] == "completed"
        assert result["counters"]["new"] == 1
        assert len(store.list_candidates(run["id"])) == 1
        assert store.list_events(run["id"])[-1]["seq"] > old_seq
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_cumulative_call_and_elapsed_budgets_survive_resume(tmp_path):
    store = Store(tmp_path)
    t = topic(store)
    provider = SlowProvider()
    settings = Settings(mode="fixture", data_dir=tmp_path, max_model_calls=3)
    runtime = Runtime(store, settings, provider)
    await runtime.start()
    run = await runtime.enqueue(t["id"])
    await asyncio.wait_for(provider.entered.wait(), 2)
    await runtime.close()
    interrupted = store.get_run(run["id"])
    assert interrupted["budget"]["search_calls"] == 1
    assert interrupted["budget"]["read_calls"] == 1
    assert interrupted["budget"]["model_calls"] == 2
    assert interrupted["budget"]["elapsed_seconds"] > 0
    restarted = Runtime(Store(tmp_path), settings, SyntheticProvider())
    await restarted.start()
    try:
        await restarted.resume(run["id"])
        result = await restarted.wait(run["id"])
        assert result["status"] == "completed_with_warnings"
        assert result["budget"]["model_calls"] == 3
        assert result["budget"]["read_calls"] == 2
        assert result["budget"]["search_calls"] == 1
        assert result["budget"]["elapsed_seconds"] >= interrupted["budget"]["elapsed_seconds"]
        assert "budget" in result["stop_reason"].lower()
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_late_reader_result_after_cancel_is_discarded(tmp_path):
    class LateProvider(SlowProvider):
        async def read(self, url):
            self.entered.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                pass  # A misbehaving integration suppresses cancellation and delivers a late response.
            return await SyntheticProvider.read(self, url)

    store = Store(tmp_path)
    t = topic(store)
    provider = LateProvider()
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), provider)
    await runtime.start()
    try:
        run = await runtime.enqueue(t["id"])
        await asyncio.wait_for(provider.entered.wait(), 2)
        cancelled = await runtime.cancel(run["id"])
        assert cancelled["status"] == "cancelled"
        assert store.list_candidates(run["id"])[0]["document"] is None
        assert store.list_documents(t["id"]) == []
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_elapsed_timeout_cancels_reader_and_preserves_pending(tmp_path):
    store = Store(tmp_path)
    t = topic(store)
    provider = SlowProvider()
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path, max_seconds=0.2), provider)
    await runtime.start()
    try:
        result = await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        assert result["status"] == "completed_with_warnings"
        assert "time budget" in result["stop_reason"]
        assert result["counters"]["pending"] == 1
        assert provider.cancelled
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_actual_process_death_releases_lock_and_requires_resume(tmp_path):
    import subprocess
    import sys

    script = """
import asyncio, os, signal, sys
from pathlib import Path
from topicwatch.config import Settings
from topicwatch.runtime import Runtime
from topicwatch.store import Store
class Dies:
    async def action(self, context):
        os.kill(os.getpid(), signal.SIGKILL)
async def go():
    store = Store(Path(sys.argv[1]))
    t = store.create_topic({'title': 'Process recovery', 'description': 'Explicit synthetic process recovery test.'})
    runtime = Runtime(store, Settings(mode='fixture', data_dir=Path(sys.argv[1])), Dies())
    await runtime.start()
    run = await runtime.enqueue(t['id'])
    await runtime.wait(run['id'])
asyncio.run(go())
"""
    killed = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", script, str(tmp_path)],
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert killed.returncode == -9
    store = Store(tmp_path)
    run = store.list_runs()[0]
    assert run["status"] == "running"
    runtime = Runtime(store, Settings(mode="fixture", data_dir=tmp_path), SyntheticProvider())
    await runtime.start()
    try:
        assert store.get_run(run["id"])["status"] == "interrupted"
        assert store.get_run(run["id"])["budget"]["model_calls"] == 1
        await runtime.resume(run["id"])
        resumed = await runtime.wait(run["id"])
        assert resumed["counters"]["new"] == 1
        assert resumed["budget"]["model_calls"] == 5
    finally:
        await runtime.close()
