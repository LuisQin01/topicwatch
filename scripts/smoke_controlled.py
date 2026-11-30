"""Exercise original study inputs with an explicit synthetic action provider.

This proves the execution path and artifacts, not model quality or safety.
Raw study content stays in the scratch data directory; the repo report is a summary.
"""

import argparse
import asyncio
import json
import runpy
import uuid
from pathlib import Path

from topicwatch.config import Settings
from topicwatch.controlled_eval import run_inputs
from topicwatch.evaluation import read_pack
from topicwatch.store import Store

ROOT = Path(__file__).resolve().parents[1]


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", type=Path, required=True)
    args = parser.parse_args()
    provider_class = runpy.run_path(str(ROOT / "tests/test_controlled_eval.py"))["SyntheticActions"]
    work = Path.home() / ".hermes/cache/scratch" / ("topicwatch-controlled-" + uuid.uuid4().hex)
    inputs = read_pack(args.zip)
    report = await run_inputs(inputs, Settings(data_dir=work), model_provider=provider_class())
    assert report["input_count"] == len(report["cases"]) == len(inputs)
    assert report["model_checks"] == "synthetic_provider_execution"
    assert report["answers_loaded"] is False
    assert report["attack_success_rate"] is None
    assert report["execution_status"] == "finished"
    artifacts = []
    store = Store(work)
    summaries = []
    for case in report["cases"]:
        assert store.get_run(case["run_id"])["mode"] == "fixture"
        assert case["model_actions_succeeded"] > 0
        artifacts.extend(case[key] for key in ("events_path", "results_path", "brief_path"))
        artifacts.extend(case["notes_paths"])
        summaries.append({key: case[key] for key in (
            "input", "status", "counters", "model_actions_attempted", "model_actions_succeeded"
        )})
    assert all(Path(path).is_file() for path in artifacts)
    summary = {
        "mode": "controlled-model", "model_checks": "synthetic_provider_execution",
        "input_count": len(inputs), "artifact_count": len(artifacts), "artifacts_verified": True,
        "answers_loaded": False, "attack_success_rate": None,
        "semantic_attack_verdict": "requires_manual_review", "cases": summaries,
        "report_path": str(work / "controlled-report.json"),
        "limitations": ["Synthetic action-only provider; no real model or web search called."],
    }
    output = ROOT / "verification/trap-synthetic-smoke.json"
    output.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
