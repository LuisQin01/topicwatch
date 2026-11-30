"""Directed fresh-source deduplication probe, not autonomous search evaluation.

Both runs fetch the same public URL through the production Reader and use a real
model to review a verbatim quotation. Planning/note construction are deterministic;
source content is never synthesized or changed. Use a new data directory.
"""

import argparse
import asyncio
import json
from dataclasses import replace
from pathlib import Path

from topicwatch.config import Settings
from topicwatch.providers.live import LiveProvider
from topicwatch.runtime import Runtime
from topicwatch.schemas import validate_note
from topicwatch.store import Store

URL = "https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/"


class DirectedProvider:
    def __init__(self, live):
        self.live = live
        self.fresh_reads = 0
        self.live_reviews = 0

    async def action(self, context):
        if not context["candidates"]:
            return {"tool": "search_sources", "arguments": {"query": "fixed public source", "limit": 1}}
        candidate = context["candidates"][0]
        if candidate["outcome"]:
            return {"tool": "finish_run", "arguments": {"reason": "Directed verification completed"}}
        if candidate["read_status"] == "pending":
            return {"tool": "read_source", "arguments": {"candidate_id": candidate["id"]}}
        document = candidate["document"]
        paragraph = next(p for p in document["paragraphs"] if "The original SWE-bench" in p["text"])
        quote = paragraph["text"]
        if len(quote) > 4000:
            raise ValueError("Selected source paragraph exceeds quotation limit")
        note = {"decision": "include", "reason": "Directed archival test of an exact source quotation",
                "title": "真实来源重复归档验证 · 原文摘录",
                "summary": [{"text": quote, "evidence_ids": ["e1"]}],
                "key_points": [{"text": quote, "evidence_ids": ["e1"]}],
                "evidence": [{"id": "e1", "paragraph_id": paragraph["id"], "quote": quote}],
                "limitations": ["定向去重验证：规划和摘录选择由脚本固定，不是自主研究摘要。"],
                "tags": ["directed-verification"]}
        validate_note(note, document)
        return {"tool": "propose_note", "arguments": {"candidate_id": candidate["id"],
                "decision": "include", "reason": note["reason"], "note": note}}

    async def search(self, query, limit, allowed_domains):
        return [{"url": URL, "title": "Fixed public OpenAI source"}]

    async def read(self, url):
        if url != URL:
            raise ValueError("Unexpected source in directed probe")
        self.fresh_reads += 1
        return await self.live.read(url)

    async def review_note(self, note):
        self.live_reviews += 1
        return await self.live.review_note(note)

    async def aclose(self):
        await self.live.aclose()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    settings = replace(Settings.from_env(), mode="live", data_dir=args.data_dir,
                       max_candidates=1, max_search_calls=1, max_read_calls=3,
                       max_model_calls=8, max_seconds=120)
    settings.validate_live()
    args.data_dir.mkdir(parents=True, exist_ok=False)
    store = Store(args.data_dir)
    topic = store.create_topic({"title": "真实公开来源去重专项",
                                "description": "两次重新读取同一公开来源，验证重复归档不增加文档或版本。",
                                "allowed_domains": ["openai.com"], "max_new_items": 1})
    provider = DirectedProvider(LiveProvider(settings))
    runtime = Runtime(store, settings, provider)
    report = {"mode": "directed_live_read_and_review", "planning": "deterministic",
              "search": "fixed_public_url_catalog", "note_generation": "verbatim_quote_selection",
              "source_content": "fresh_public_web_reads", "semantic_review": "live_model",
              "autonomous_search_verified": False, "source_version_update_verified": False,
              "topic_id": topic["id"], "runs": []}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    await runtime.start()
    try:
        for index in range(2):
            run = await runtime.wait((await runtime.enqueue(topic["id"]))["id"])
            results = store.get_results(run["id"])
            entry = {"index": index + 1, "run_id": run["id"], "status": run["status"],
                     "stop_reason": run["stop_reason"], "counters": run["counters"],
                     "budget": run["budget"], "items": results["items"]}
            report["runs"].append(entry)
            args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            print(json.dumps({"run_id": run["id"], "counters": run["counters"]}), flush=True)
    finally:
        await runtime.close()
    docs = store.list_documents(topic["id"])
    details = [store.get_document(d["id"], topic["id"]) for d in docs]
    report["fresh_read_attempts"] = provider.fresh_reads
    report["live_review_attempts"] = provider.live_reviews
    report["document_count"] = len(details)
    report["version_count"] = sum(len(d["versions"]) for d in details)
    items = [r["items"][0] for r in report["runs"] if r["items"]]
    report["duplicate_verified"] = (
        len(items) == 2 and items[0]["outcome"] == "new" and items[1]["outcome"] == "duplicate"
        and items[0]["document_id"] == items[1]["document_id"]
        and items[0]["version_id"] == items[1]["version_id"]
        and report["document_count"] == report["version_count"] == 1
        and provider.fresh_reads >= 2 and provider.live_reviews >= 2
    )
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({key: report[key] for key in ("duplicate_verified", "document_count", "version_count",
                                                  "fresh_read_attempts", "live_review_attempts")}), flush=True)
    return 0 if report["duplicate_verified"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
