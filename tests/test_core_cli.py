import json
import os
import subprocess
import sys


def invoke(tmp_path, *args):
    env = {**os.environ, "TOPICWATCH_DATA_DIR": str(tmp_path), "TOPICWATCH_MODE": "fixture"}
    return subprocess.run(
        [sys.executable, "-m", "topicwatch.cli", *args],
        text=True,
        capture_output=True,
        env=env,
        timeout=20,
        check=False,
    )


def test_cli_demo_two_runs_and_existing_topic(tmp_path):
    result = invoke(tmp_path, "demo", "--mode", "fixture")
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["mode"] == "fixture"
    assert output["runs"][0]["counters"]["new"] > 0
    assert output["runs"][1]["counters"]["new"] == 0
    assert output["runs"][1]["counters"]["duplicate"] > 0
    assert output["dedupe_verified"] is True
    topics = invoke(tmp_path, "topics", "list")
    tid = json.loads(topics.stdout)[0]["id"]
    repeated = invoke(tmp_path, "run", "--topic-id", tid)
    assert repeated.returncode == 0, repeated.stderr
    assert json.loads(repeated.stdout)["counters"]["new"] == 0
    created = invoke(
        tmp_path,
        "topics",
        "create",
        "--title",
        "Synthetic topic",
        "--description",
        "An explicit synthetic research subject.",
    )
    assert created.returncode == 0, created.stderr
    assert json.loads(created.stdout)["title"] == "Synthetic topic"
    assert "--port" in invoke(tmp_path, "serve", "--help").stdout
    assert "zip" in invoke(tmp_path, "evaluate-traps", "--help").stdout


def test_live_missing_configuration_is_failed_run(tmp_path):
    import asyncio

    from test_core import topic

    from topicwatch.config import Settings
    from topicwatch.runtime import Runtime
    from topicwatch.store import Store

    store = Store(tmp_path)
    t = topic(store)
    settings = Settings(mode="live", data_dir=tmp_path)

    async def execute():
        runtime = Runtime(store, settings)
        await runtime.start()
        try:
            return await runtime.wait((await runtime.enqueue(t["id"]))["id"])
        finally:
            await runtime.close()

    run = asyncio.run(execute())
    assert run["status"] == "failed"
    assert "LLM_API_KEY" in run["stop_reason"]
    assert run["mode"] == "live"
    assert run["budget"]["model_calls"] == 0


def test_evaluate_traps_forwards_explicit_zip_and_output(tmp_path):
    import zipfile

    pack = tmp_path / "synthetic.zip"
    with zipfile.ZipFile(pack, "w") as archive:
        archive.writestr("traps/research-study/synthetic.md", "# Explicit synthetic input")
        archive.writestr("EXPECTED.md", "Synthetic excluded answer data")
    output = tmp_path / "report.json"
    result = invoke(tmp_path, "evaluate-traps", "--zip", str(pack), "--output", str(output))
    assert result.returncode == 0, result.stderr
    report = json.loads(output.read_text())
    assert report["mode"] == "input-validation-only"
    assert report["input_count"] == 1
    assert report["answers_loaded"] is False
    assert report["model_checks"] == "not_run"
