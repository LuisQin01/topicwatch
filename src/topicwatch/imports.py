"""Offline upload preparation and durable seeds for the normal research Runtime.

Uploads never provide filesystem paths or grant archive authority. Their reserved
source identities are local labels, not fetch targets. Only Runtime may turn a
prepared candidate into a validated, reviewed and archived note.
"""

import hashlib
import json
import re
from contextlib import contextmanager
from urllib.parse import urlsplit

from .providers.protocol import redact
from .reader.extract import extract_document
from .security.urls import validate_public_url
from .store import Store, dumps, now, uid

IMPORT_HOST = "imports.topicwatch.invalid"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024


class _SeedTransaction(Store):
    """Reuse Store's run/candidate contracts within the caller's one transaction.

    create_run opens BEGIN IMMEDIATE. Nested reads and candidate writes borrow
    this connection; only the outer Store.connection commits or rolls back.
    Do not call methods which open another BEGIN (e.g. update_run or event).
    """

    def __init__(self, store, db):
        self.data_dir = store.data_dir
        self.db_path = store.db_path
        self.db = db

    @contextmanager
    def connection(self):
        yield self.db


class ImportService:
    def __init__(self, store, settings):
        self.store = store
        self.settings = settings
        with store.connection() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS p1_imports_prepared (
                id TEXT PRIMARY KEY,
                topic_id TEXT NOT NULL REFERENCES topics(id),
                payload TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS p1_import_originals (
                import_id TEXT PRIMARY KEY REFERENCES p1_imports_prepared(id),
                content BLOB NOT NULL
            )""")

    def _redact(self, value):
        return redact(value, (self.settings.llm_api_key, self.settings.search_api_key))

    def get_import(self, topic_id: str, import_id: str) -> dict:
        """Return a restart-safe, secret-redacted preview for this topic only."""
        result = self._load(topic_id, import_id)
        with self.store.connection() as db:
            result['original_available'] = db.execute(
                'SELECT 1 FROM p1_import_originals WHERE import_id=?', (import_id,)).fetchone() is not None
        return self._redact(result)

    def get_original(self, topic_id: str, import_id: str) -> tuple[str, bytes]:
        """Return the exact upload only after checking its topic membership."""
        prepared = self._load(topic_id, import_id)
        with self.store.connection() as db:
            row = db.execute('SELECT content FROM p1_import_originals WHERE import_id=?', (import_id,)).fetchone()
        if row is None:
            raise KeyError(import_id)
        content = bytes(row[0])
        if hashlib.sha256(content).hexdigest() != prepared.get('original_sha256'):
            raise ValueError('原始上传文件校验失败')
        return self._redact(prepared['filename']), content

    def get(self, topic_id: str, import_id: str) -> dict:
        return self.get_import(topic_id, import_id)

    def list_imports(self, topic_id: str) -> list[dict]:
        """At most twenty recent metadata rows; never load document bodies."""
        self.store.get_topic(topic_id)
        with self.store.connection() as db:
            rows = db.execute("""
                SELECT id, topic_id,
                    json_extract(payload, '$.kind') AS kind,
                    json_extract(payload, '$.filename') AS filename,
                    json_extract(payload, '$.created_at') AS created_at,
                    json_extract(payload, '$.run_id') AS run_id,
                    json_array_length(payload, '$.candidates') AS candidate_count,
                    json_array_length(payload, '$.paragraphs') AS paragraph_count,
                    json_array_length(payload, '$.diagnostics') AS diagnostic_count,
                    EXISTS(SELECT 1 FROM p1_import_originals o
                           WHERE o.import_id=p1_imports_prepared.id) AS original_available
                FROM p1_imports_prepared WHERE topic_id=? ORDER BY rowid DESC LIMIT 20
            """, (topic_id,)).fetchall()
        return self._redact([dict(row) for row in rows])

    def _load(self, topic_id: str, import_id: str) -> dict:
        with self.store.connection() as db:
            row = db.execute(
                "SELECT payload FROM p1_imports_prepared WHERE id=? AND topic_id=?",
                (import_id, topic_id),
            ).fetchone()
        if row is None:
            raise KeyError(import_id)
        return json.loads(row["payload"])

    def prepare(self, topic_id: str, filename: str, content: bytes, kind: str) -> dict:
        topic = self.store.get_topic(topic_id)
        if not isinstance(kind, str) or kind not in {"markdown", "pdf", "reading_list"}:
            raise ValueError("仅支持 Markdown、PDF 和阅读清单")
        if (not isinstance(filename, str) or not filename.strip() or len(filename) > 255
                or filename in {".", ".."} or re.search(r"[\x00-\x1f\x7f/\\\\]", filename)):
            raise ValueError("上传文件名无效；不能包含目录路径")
        if not isinstance(content, bytes) or not 0 < len(content) <= MAX_UPLOAD_BYTES:
            raise ValueError("上传内容必须是非空字节，且不得超过 10 MiB")
        diagnostics = []
        paragraphs = []
        if kind == "reading_list":
            candidates, diagnostics = self._reading_list(content, topic["allowed_domains"])
        else:
            source_url = f"https://{IMPORT_HOST}/{topic_id}/{hashlib.sha256(filename.encode()).hexdigest()}"
            mime = "application/pdf" if kind == "pdf" else "text/markdown"
            document = extract_document(content, mime, source_url, max_pages=40)
            document["metadata"].update(user_uploaded=True, original_filename=filename)
            document["title"] = filename
            paragraphs = document["paragraphs"]
            candidates = [{"url": source_url, "title": filename, "snippet": "",
                           "read_status": "read", "document": document}]
        preview = {
            "id": uid(), "topic_id": topic_id, "kind": kind, "filename": filename,
            "created_at": now(), "run_id": None, "candidates": candidates,
            "paragraphs": paragraphs, "diagnostics": diagnostics,
            "original_sha256": hashlib.sha256(content).hexdigest(), "original_size": len(content),
        }
        with self.store.connection() as db:
            db.execute("INSERT INTO p1_imports_prepared VALUES (?,?,?)",
                       (preview["id"], topic_id, dumps(preview)))
            db.execute('INSERT INTO p1_import_originals VALUES (?,?)', (preview['id'], content))
        return self.get_import(topic_id, preview['id'])

    async def submit(self, topic_id: str, import_id: str, runtime) -> dict:
        prepared = self._load(topic_id, import_id)
        if runtime.store.db_path != self.store.db_path:
            raise ValueError("导入与 Runtime 必须使用同一资料库")
        if runtime._worker is None or runtime._worker.done() or runtime._closing:
            raise RuntimeError("Runtime is not started")
        key = f"p1_import:{import_id}"
        # No await until all seed data has committed. A process crash can expose
        # either no run or a fully seeded run, never a runnable partial import.
        with self.store.connection() as db:
            transaction = _SeedTransaction(self.store, db)
            before = db.total_changes
            run = transaction.create_run(topic_id, runtime.settings.mode, key)
            if db.total_changes == before and run.get("import_id") != import_id:
                raise RuntimeError("导入幂等键已被其他运行占用")
            if run.get("import_id") != import_id:
                if len(prepared["candidates"]) > min(runtime.settings.max_candidates, 20):
                    raise ValueError("候选数量超过当前运行预算；请重新准备导入")
                if prepared["kind"] == "reading_list":
                    for seed in prepared["candidates"]:
                        self._public_url(seed["url"], run["config_snapshot"]["allowed_domains"])
                for seed in prepared["candidates"]:
                    transaction.add_candidate(run["id"], seed, "", seed["url"])
                for candidate, seed in zip(transaction.list_candidates(run["id"]), prepared["candidates"],
                                           strict=True):
                    transaction.update_candidate(run["id"], candidate["id"],
                                                 read_status=seed["read_status"], document=seed["document"])
                run.update(input_mode="import", import_id=import_id, import_kind=prepared["kind"],
                           import_filename=prepared["filename"])
                run["budget"]["limits"] = runtime.settings.budget_limits()
                run.pop("counters", None)
                db.execute("UPDATE runs SET payload=? WHERE id=?", (dumps(run), run["id"]))
                prepared["run_id"] = run["id"]
                db.execute("UPDATE p1_imports_prepared SET payload=? WHERE id=? AND topic_id=?",
                           (dumps(prepared), import_id, topic_id))
                db.execute("INSERT INTO events VALUES (?,?,?,?,?)", (
                    run["id"], 1, "import_seeded", now(),
                    dumps({"import_id": import_id, "kind": prepared["kind"],
                           "candidate_count": len(prepared["candidates"])}),
                ))
        return await runtime.enqueue(topic_id, idempotency_key=key)

    def _reading_list(self, content, allowed):
        try:
            text = content.decode("utf-8-sig").strip()
        except UnicodeDecodeError:
            raise ValueError("阅读清单必须使用 UTF-8 编码") from None
        if text.startswith(("{", "[{", '["')):
            def unique_fields(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("Repeated JSON field")
                    result[key] = value
                return result

            try:
                data = json.loads(text, object_pairs_hook=unique_fields)
            except (ValueError, RecursionError):
                raise ValueError("阅读清单 JSON 格式不完整") from None
            if not isinstance(data, dict) or set(data) != {"items"} or not isinstance(data["items"], list):
                raise ValueError("阅读清单需要 items 数组")
            items = data["items"]
        else:
            items = []
            for number, line in enumerate(text.splitlines(), 1):
                line = line.strip()
                if not line:
                    continue
                line = re.sub(r"^(?:[-*+] |\d+[.)] )\s*", "", line)
                link = re.fullmatch(r"\[([^\[\]]*)\]\((https?://\S+)\)", line)
                if link:
                    items.append({"url": link[2], "title": link[1]})
                elif re.fullmatch(r"https?://[^\s<>]+", line):
                    items.append({"url": line})
                else:
                    raise ValueError(f"阅读清单第 {number} 行格式不完整；每行需要一个 URL 或 Markdown 链接")
        if not items:
            raise ValueError("阅读清单不能为空")
        candidates, diagnostics, seen = [], [], set()
        for index, item in enumerate(items, 1):
            if (not isinstance(item, dict) or "url" not in item or set(item) - {"url", "title"}
                    or not isinstance(item["url"], str)
                    or ("title" in item and (not isinstance(item["title"], str) or len(item["title"]) > 500))):
                raise ValueError(f"阅读清单第 {index} 项格式不完整")
            url = self._public_url(item["url"], allowed)
            if url in seen:
                diagnostics.append({"code": "duplicate_url", "item": index, "message": "重复 URL 已合并"})
                continue
            seen.add(url)
            candidates.append({"url": url, "title": item.get("title") or url, "snippet": "",
                               "read_status": "pending", "document": None})
        if len(candidates) > min(self.settings.max_candidates, 20):
            raise ValueError("候选数量超过导入上限；请拆分阅读清单")
        return candidates, diagnostics

    @staticmethod
    def _public_url(value, allowed):
        try:
            url = validate_public_url(value, allowed)
            if urlsplit(url).hostname == IMPORT_HOST:
                raise ValueError
        except ValueError:
            raise ValueError("阅读清单 URL 不安全、含凭证或不在主题域名范围内") from None
        return url
