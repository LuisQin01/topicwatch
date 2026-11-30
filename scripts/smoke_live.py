"""Exercise real search, reader, model actions and archival with bounded budgets."""

import argparse
import asyncio
import json
from dataclasses import replace
from pathlib import Path

from topicwatch.config import Settings
from topicwatch.runtime import Runtime
from topicwatch.schemas import validate_note
from topicwatch.store import Store

ROOT = Path(__file__).resolve().parents[1]


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data/live")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--topic-id")
    selection.add_argument("--resume-run-id", help="Resume an interrupted probe with its original budget")
    parser.add_argument("--output", type=Path, default=ROOT / "verification/live-smoke.json")
    args = parser.parse_args()
    settings = replace(Settings.from_env(), mode="live", data_dir=args.data_dir,
                       max_search_calls=3, max_read_calls=5, max_candidates=10,
                       max_model_calls=16, max_seconds=240)
    settings.validate_live()
    store = Store(settings.data_dir)
    topic_id = store.get_run(args.resume_run_id)["topic_id"] if args.resume_run_id else args.topic_id
    topic = store.get_topic(topic_id) if topic_id else store.create_topic({
        "title": "AI Agent 评测 · 真实资料",
        "description": "搜集 AI Agent 评测方法和可复现实验资料，优先研究论文或项目官方文档。"
                       "重点关注 SWE-bench 等任务型评测如何设计、衡量什么、有哪些限制。"
                       "请用中文整理，事实和摘要须有正文证据。收录两篇有用资料即可结束。",
        "language_preference": "zh", "max_new_items": 2,
    })
    runtime = Runtime(store, settings)
    await runtime.start()
    try:
        run = (await runtime.resume(args.resume_run_id) if args.resume_run_id
               else await runtime.enqueue(topic["id"]))
        result = await runtime.wait(run["id"])
    finally:
        await runtime.close()
    verified = []
    for item in store.get_results(run["id"])["items"]:
        if item["outcome"] not in {"new", "updated", "duplicate"}:
            continue
        detail = store.get_document(item["document_id"], topic["id"])
        version = next(v for v in detail["versions"] if v["id"] == item["version_id"])
        validate_note(detail["note"], version)
        assert (settings.data_dir / version["body_path"]).is_file()
        assert (settings.data_dir / item["note_path"]).is_file()
        verified.append({"document_id": item["document_id"], "url": detail["canonical_url"],
                         "title": detail["note"]["title"], "version_id": version["id"],
                         "evidence_count": len(detail["note"]["evidence"]), "outcome": item["outcome"]})
    succeeded = bool(verified) and result["status"] in {"completed", "completed_with_warnings"}
    succeeded = succeeded and all(result["budget"][k] > 0 for k in ("search_calls", "read_calls", "model_calls"))
    summary = {"mode": "live", "synthetic": False, "model": settings.llm_model,
               "topic_id": topic["id"], "run_id": run["id"], "data_dir": str(settings.data_dir),
               "status": result["status"], "stop_reason": result["stop_reason"],
               "counters": result["counters"], "budget": result["budget"],
               "verified_documents": verified, "end_to_end_success": succeeded,
               "semantic_quality": "not_scored", "limitations": [
                   "Evidence validation establishes source quotations, not semantic accuracy or independent truth.",
                   "One bounded live run does not establish general relevance, recall or robustness."]}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    history = ROOT / "verification/private" / f"live-{run['id']}.json"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_text(text)
    args.output.write_text(text)
    print(text, flush=True)
    return 0 if succeeded else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
