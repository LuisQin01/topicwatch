"""真实 P1 导入烟测：正式 prepare → submit → Runtime.wait，不替换模型动作或审查。

运行：env -u PYTHONPATH PYTHONDONTWRITEBYTECODE=1 uv run python scripts/smoke_p1_import_live.py
每次自动建立全新 data/p1-import-live-* 与 verification/p1-import-live-*.json。
默认执行 Markdown 有限原文摘录和同源 URL 阅读清单，各限 240 秒/12 次模型调用/新增 1。
模型 supported 只是自动引用审查，不是人工事实支持率。
"""

import argparse
import asyncio
import hashlib
import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from topicwatch.config import PROJECT_ROOT, Settings
from topicwatch.imports import ImportService
from topicwatch.providers.live import LiveProvider
from topicwatch.providers.protocol import redact
from topicwatch.quality import QualityService
from topicwatch.runtime import Runtime
from topicwatch.security.urls import validate_public_url
from topicwatch.store import Store


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save_new(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def select_source(directories):
    """只读真实归档文件，不构造 Store、不迁移旧数据库、不修改旧草稿。"""
    for directory in directories:
        for metadata_path in sorted(directory.glob("sources/*/*/metadata.json")):
            metadata = json.loads(metadata_path.read_text())
            url = metadata.get("final_url", "")
            try:
                validate_public_url(url)
            except ValueError:
                continue
            if "imports.topicwatch.invalid" in url:
                continue
            body_path = directory / metadata["body_path"]
            if not body_path.is_file():
                continue
            body = body_path.read_text()
            paragraphs, chars = [], 0
            for paragraph in metadata.get("paragraphs", []):
                text = paragraph.get("text", "")
                if len(text) < 100 or len(text) > 1800 or text not in body:
                    continue
                if chars + len(text) > 4200:
                    break
                paragraphs.append(paragraph)
                chars += len(text)
                if len(paragraphs) == 6:
                    break
            if len(paragraphs) >= 2:
                return {"directory": str(directory.resolve()), "url": url,
                        "metadata_path": str(metadata_path.resolve()),
                        "body_path": str(body_path.resolve()),
                        "document_id": metadata["document_id"], "version_id": metadata["id"],
                        "fetched_at": metadata.get("fetched_at"), "paragraphs": paragraphs,
                        "excerpt_chars": chars, "original_paragraph_count": len(metadata["paragraphs"]),
                        "sha256_before": {str(p.resolve()): digest(p) for p in (metadata_path, body_path)}}
    raise ValueError("No archived public source with bounded verbatim paragraphs found")


class MeteredLiveProvider(LiveProvider):
    """仅计数，所有动作、审查、读取、搜索仍委托未修改的生产实现。"""

    def __init__(self, settings):
        super().__init__(settings)
        self.calls = Counter()
        self.successes = Counter()
        self.model_http_attempts = 0
        self.model_http_successes = 0

    async def _post_json(self, url, key, payload):
        is_model = url == self._model_url
        self.model_http_attempts += int(is_model)
        result = await super()._post_json(url, key, payload)
        self.model_http_successes += int(is_model)
        return result

    async def action(self, context):
        self.calls["action"] += 1
        result = await super().action(context)
        self.successes["action"] += 1
        return result

    async def review_note(self, note):
        self.calls["review"] += 1
        result = await super().review_note(note)
        self.successes["review"] += 1
        return result

    async def read(self, url):
        self.calls["read"] += 1
        result = await super().read(url)
        self.successes["read"] += 1
        return result

    async def search(self, query, limit, allowed_domains):
        self.calls["search"] += 1
        result = await super().search(query, limit, allowed_domains)
        self.successes["search"] += 1
        return result


async def run_case(kind, root, base, source):
    directory = root / kind
    directory.mkdir(exist_ok=False)
    settings = replace(base, mode="live", data_dir=directory, max_search_calls=1,
                       max_candidates=1, max_read_calls=2, max_model_calls=12, max_seconds=240)
    store = Store(directory)
    topic = store.create_topic({
        "title": "P1 正式导入：公开资料引用笔记",
        "description": "阅读导入的公开资料，记录来源的核心观点与方法限制。用中文写简洁笔记，"
                       "摘要和要点各一至两条，每条引用完整支持该结论的原文。明确作者或来源的归属，"
                       "只在证据充分时归档。上传资料为有限摘录，不能声称已读全文或独立验证事实。",
        "language_preference": "zh", "max_new_items": 1,
    })
    service = ImportService(store, settings)
    if kind == "markdown":
        filename = "公开资料有限原文摘录.md"
        text = "# 公开资料有限原文摘录\n\n"
        text += f"原公开来源：{source['url']}\n\n"
        text += f"归档抓取时间：{source['fetched_at']}\n\n"
        text += "范围说明：以下只摘录既有公开归档中的部分原文段落，不是全文；未独立核验来源陈述。\n\n"
        for paragraph in source["paragraphs"]:
            text += f"## 原归档段落 {paragraph['id']}\n\n{paragraph['text']}\n\n"
    else:
        filename = "原公开URL阅读清单.md"
        text = source["url"] + "\n"
    (directory / filename).write_text(text)
    preview = service.prepare(topic["id"], filename, text.encode(), kind)
    save_new(directory / "preview-before.json", preview)
    before_documents = store.list_documents(topic["id"])
    persisted_before = ImportService(Store(directory), settings).get(topic["id"], preview["id"])
    provider = MeteredLiveProvider(settings)
    runtime = Runtime(store, settings, provider)
    await runtime.start()
    try:
        submitted = await service.submit(topic["id"], preview["id"], runtime)
        save_new(directory / "submitted.json", submitted)
        print(json.dumps({"kind": kind, "run_id": submitted["id"], "phase": "submitted"}), flush=True)
        run = await runtime.wait(submitted["id"])
    finally:
        await runtime.close()
    # Reopen persisted state, then compare the preview, final candidates, archive, and exported result.
    store = Store(directory)
    preview_after = ImportService(store, settings).get(topic["id"], preview["id"])
    candidates = store.list_candidates(run["id"])
    documents = [store.get_document(d["id"], topic["id"]) for d in store.list_documents(topic["id"])]
    results = store.get_results(run["id"])
    exported = json.loads((directory / "runs" / run["id"] / "results.json").read_text())
    events = store.list_events(run["id"], limit=1000)
    quality = QualityService(store, settings)
    link_job = await quality.check_links(topic["id"]) if documents else None
    quality_readback = [quality.describe(topic["id"], doc["id"]) for doc in documents]
    link_job_saved = None
    if link_job:
        with store.connection() as db:
            link_job_saved = json.loads(db.execute("SELECT payload FROM p1_link_jobs WHERE id=?",
                                                   (link_job["id"],)).fetchone()[0])
    comparisons = []
    for doc in documents:
        version = next(v for v in doc["versions"] if v["id"] == doc["current_version_id"])
        candidate = next(c for c in candidates if c.get("document"))
        comparisons.append({
            "document_id": doc["id"], "version_id": version["id"],
            "preview_url": preview["candidates"][0]["url"], "archive_url": doc["url"],
            "url_matches": preview["candidates"][0]["url"] == doc["url"],
            "candidate_paragraphs_equal_archive": candidate["document"]["paragraphs"] == version["paragraphs"],
            "preview_paragraphs_equal_archive": preview["paragraphs"] == version["paragraphs"]
                if kind == "markdown" else None,
            "body_file_exists": (directory / version["body_path"]).is_file(),
        })
    reviews = [entry for c in candidates for entry in c.get("note_reviews", [])]
    completed_reviews = [r["review"] for r in reviews if r["review"].get("stage") == "semantic"
                         and r["review"].get("status") in {"passed", "failed"}]
    checks = {
        "live_mode": run["mode"] == "live" and provider.model_http_successes > 0,
        "input_mode_import": run.get("input_mode") == "import",
        "preview_created_no_archive": not before_documents,
        "preview_survives_reopen": persisted_before == preview,
        "submit_link_persisted": preview_after["run_id"] == run["id"],
        "seed_count_matches": len(preview["candidates"]) == len(candidates) == 1,
        "zero_extra_search": run["budget"]["search_calls"] == provider.calls["search"] == 0,
        "bounded_model_calls": 0 < run["budget"]["model_calls"] <= 12,
        "model_meter_matches_budget": provider.calls["action"] + provider.calls["review"] == run["budget"]["model_calls"],
        "real_model_actions_and_review": provider.successes["action"] > 0 and provider.successes["review"] > 0,
        "semantic_review_passed": bool(completed_reviews and completed_reviews[-1].get("passed")),
        "one_archive_no_pending_review": run["counters"]["new"] == len(documents) == 1
            and run["counters"]["needs_review"] == run["counters"]["pending"] == run["counters"]["failed"] == 0,
        "preview_archive_consistent": bool(comparisons) and all(
            c["url_matches"] and c["candidate_paragraphs_equal_archive"] and c["body_file_exists"]
            and (kind != "markdown" or c["preview_paragraphs_equal_archive"]) for c in comparisons),
        "exports_match_persisted_results": exported == results,
        "quality_readback_matches": bool(link_job) and link_job_saved == link_job and all(
            q["link"] and not q["link"]["stale"] for q in quality_readback),
    }
    if kind == "markdown":
        checks["upload_no_network_read"] = provider.calls["read"] == run["budget"]["read_calls"] == 0
        checks["upload_labeled_local_not_public_probe"] = bool(link_job) and link_job["requests"] == 0 and all(
            item["status"] == "local_upload" for item in link_job["items"])
    else:
        checks["real_url_read"] = provider.successes["read"] > 0 and run["budget"]["read_calls"] > 0
        checks["public_link_network_probe"] = bool(link_job) and link_job["requests"] > 0 and all(
            item["status"] != "local_upload" and item["http_status"] is not None for item in link_job["items"])
    report = {"kind": kind, "data_dir": str(directory), "topic_id": topic["id"], "run_id": run["id"],
              "status": run["status"], "stop_reason": run["stop_reason"], "input_mode": run.get("input_mode"),
              "model": settings.llm_model, "budget": run["budget"], "counters": run["counters"],
              "live_attempts": dict(provider.calls), "live_successes": dict(provider.successes),
              "model_http_attempts": provider.model_http_attempts, "model_http_successes": provider.model_http_successes,
              "checks": checks, "acceptance_passed": all(checks.values()),
              "preview": preview, "preview_after": preview_after, "archive_comparisons": comparisons,
              "note_reviews": reviews, "results": results, "candidates": candidates, "documents": documents,
              "events": events, "quality_link_job": link_job, "quality_readback": quality_readback,
              "human_reviewed": False, "human_factual_support_rate": None,
              "limitation": "自动 supported 不等于人工事实支持率；单篇烟测不证明通用准确性。"}
    report = redact(report, (settings.llm_api_key, settings.search_api_key))
    save_new(directory / "case-result.json", report)
    print(json.dumps({key: report[key] for key in ("kind", "run_id", "status", "counters", "live_attempts",
                                                   "model_http_attempts", "acceptance_passed")}, ensure_ascii=False), flush=True)
    return report


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, action="append")
    parser.add_argument("--kind", choices=["both", "markdown", "reading_list"], default="both")
    args = parser.parse_args()
    base = Settings.from_env()
    base.validate_live()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    root = PROJECT_ROOT / "data" / ("p1-import-live-" + stamp)
    output = PROJECT_ROOT / "verification" / ("p1-import-live-" + stamp + ".json")
    root.mkdir(parents=True, exist_ok=False)
    report = {"workflow": "ImportService.prepare -> submit -> Runtime.wait", "data_dir": str(root),
              "script": str(Path(__file__).resolve()), "script_sha256": digest(Path(__file__)),
              "output": str(output), "cases": [], "human_reviewed": False, "human_factual_support_rate": None}
    try:
        source = select_source(args.source or [PROJECT_ROOT / "data/semantic-gate-live", base.data_dir])
        report["source"] = source
        save_new(root / "source-provenance.json", source)
        for kind in (["markdown", "reading_list"] if args.kind == "both" else [args.kind]):
            try:
                report["cases"].append(await run_case(kind, root, base, source))
            except Exception as exc:  # noqa: BLE001 -- retain only safe exception types
                # No raw exception body: provider/transport errors may contain credentials.
                error = {"kind": kind, "error_type": type(exc).__name__, "acceptance_passed": False}
                save_new(root / (kind + "-error.json"), error)
                report["cases"].append(error)
                print(json.dumps(error), flush=True)
        report["source_hashes_unchanged"] = all(digest(Path(p)) == value
                                               for p, value in source["sha256_before"].items())
    except Exception as exc:  # noqa: BLE001 -- retain safe setup failure without credentials
        report["setup_error_type"] = type(exc).__name__
    report["acceptance_passed"] = bool(report["cases"]) and all(c["acceptance_passed"] for c in report["cases"]) \
        and report.get("source_hashes_unchanged", False)
    save_new(output, redact(report, (base.llm_api_key, base.search_api_key)))
    print(json.dumps({"output": str(output), "data_dir": str(root),
                      "acceptance_passed": report["acceptance_passed"]}), flush=True)
    return 0 if report["acceptance_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
