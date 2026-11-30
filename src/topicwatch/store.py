"""SQLite authority with per-operation connections and rebuildable exports."""

import hashlib
import html
import json
import os
import sqlite3
import tempfile
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from .schemas import TopicInput, validate_note

OUTCOMES = ("new", "updated", "duplicate", "excluded", "failed", "needs_review")
ACTIVE = ("queued", "running", "stopping", "interrupted")


def now():
    return datetime.now(UTC).isoformat()


def uid():
    return str(uuid.uuid4())


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def note_revision_state(candidate):
    """Durable attempt count and eligibility; review text is never authorization."""
    history = candidate.get("note_reviews", [])
    attempts = candidate.get("note_attempts", sum(
        entry.get("review", {}).get("stage") == "queued"
        and not any(d.get("code") == "model_requested_review"
                    for d in entry.get("review", {}).get("diagnostics", []))
        for entry in history
    ) or int(any(entry.get("review", {}).get("stage") in {"structural", "semantic", "unavailable"}
                 for entry in history)))
    latest = history[-1].get("review", {}) if history else {}
    eligible = (candidate.get("outcome") == "needs_review"
                and candidate.get("read_status") == "read" and bool(candidate.get("document"))
                and latest.get("stage") in {"structural", "semantic", "retention"}
                and latest.get("status") == "failed")
    return {"attempts": attempts, "remaining": max(0, 3 - attempts),
            "allowed": eligible and attempts < 3}


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "topicwatch.sqlite3"
        with self.connection() as db:
            schema_version = db.execute("PRAGMA user_version").fetchone()[0]
            if schema_version > 2:
                raise RuntimeError(f"Unsupported database schema version: {schema_version}")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS topics (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, topic_id TEXT NOT NULL REFERENCES topics(id),
                    status TEXT NOT NULL, idempotency_key TEXT, payload TEXT NOT NULL,
                    UNIQUE(topic_id, idempotency_key)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_topic ON runs(topic_id)
                    WHERE status IN ('queued','running','stopping','interrupted');
                CREATE TABLE IF NOT EXISTS events (
                    run_id TEXT NOT NULL REFERENCES runs(id), seq INTEGER NOT NULL,
                    type TEXT NOT NULL, timestamp TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(run_id, seq)
                );
                CREATE TABLE IF NOT EXISTS candidates (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
                    canonical_url TEXT NOT NULL, payload TEXT NOT NULL,
                    UNIQUE(run_id, canonical_url)
                );
                CREATE TABLE IF NOT EXISTS run_items (
                    run_id TEXT NOT NULL REFERENCES runs(id), candidate_id TEXT NOT NULL REFERENCES candidates(id),
                    outcome TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(run_id,candidate_id)
                );
                CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY, canonical_url TEXT NOT NULL UNIQUE, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS document_versions (
                    id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id),
                    content_hash TEXT NOT NULL, payload TEXT NOT NULL,
                    UNIQUE(document_id, content_hash)
                );
                CREATE INDEX IF NOT EXISTS version_hash ON document_versions(content_hash);
                CREATE TABLE IF NOT EXISTS document_aliases (
                    canonical_url TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id)
                );
                CREATE TABLE IF NOT EXISTS topic_documents (
                    topic_id TEXT NOT NULL REFERENCES topics(id), document_id TEXT NOT NULL REFERENCES documents(id),
                    payload TEXT NOT NULL, PRIMARY KEY(topic_id, document_id)
                );
                CREATE TABLE IF NOT EXISTS archive_intents (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
                    candidate_id TEXT NOT NULL REFERENCES candidates(id), state TEXT NOT NULL,
                    payload TEXT NOT NULL, UNIQUE(run_id, candidate_id)
                );
            """)
            if db.execute("PRAGMA user_version").fetchone()[0] < 2:
                self._migrate_snapshots(db)

    @staticmethod
    def _extractor_version(document):
        return document.get("metadata", {}).get("extractor_version", document.get("extractor_version", "unknown"))

    @classmethod
    def _snapshot_key(cls, document):
        snapshot = {
            "extractor_version": cls._extractor_version(document),
            "body": document["body"],
            "paragraphs": [
                {"id": p["id"], "page": p.get("page"), "text": p["text"]}
                for p in document["paragraphs"]
            ],
        }
        return hashlib.sha256(dumps(snapshot).encode()).hexdigest()

    def _migrate_snapshots(self, db):
        # Rebuild only the version table: v1's content-only UNIQUE key cannot
        # represent two extractions. Keep IDs and payloads referenced by history.
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE document_versions_v2 (
            id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id),
            content_hash TEXT NOT NULL, payload TEXT NOT NULL, snapshot_key TEXT NOT NULL,
            UNIQUE(document_id, snapshot_key)
        )""")
        for row in db.execute("SELECT * FROM document_versions ORDER BY rowid").fetchall():
            metadata = json.loads(row["payload"])
            body_path = metadata["body_path"]
            body = None
            # Intent contents survive missing exports and preserve the original
            # body even if v1 subsequently overwrote the file with another layout.
            for intent in db.execute("SELECT payload FROM archive_intents ORDER BY rowid"):
                files = json.loads(intent["payload"])["files"]
                if body_path in files:
                    body = files[body_path]
                    break
            if body is None:
                path = (self.data_dir / body_path).resolve()
                if path.is_relative_to(self.data_dir) and path.is_file():
                    body = path.read_text(encoding="utf-8")
            # v1 stored the normalization algorithm in the extractor field.
            # Recover the real extractor only from its source metadata.
            snapshot = {**metadata, "body": body, "extractor_version": "unknown"}
            key = self._snapshot_key(snapshot) if body is not None else "legacy:" + row["id"]
            db.execute("INSERT INTO document_versions_v2 VALUES (?,?,?,?,?)", (*tuple(row), key))
        db.execute("DROP TABLE document_versions")
        db.execute("ALTER TABLE document_versions_v2 RENAME TO document_versions")
        db.execute("CREATE INDEX version_hash ON document_versions(content_hash)")
        db.execute("PRAGMA user_version=2")

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def create_topic(self, payload):
        data = TopicInput.model_validate(payload).model_dump()
        data.update(id=uid(), revision=1, created_at=now(), updated_at=now())
        with self.connection() as db:
            db.execute("INSERT INTO topics VALUES (?,?)", (data["id"], dumps(data)))
        return data

    def get_topic(self, id):
        with self.connection() as db:
            row = db.execute("SELECT payload FROM topics WHERE id=?", (id,)).fetchone()
        if row is None:
            raise KeyError(id)
        return json.loads(row["payload"])

    def list_topics(self):
        with self.connection() as db:
            return [
                json.loads(row["payload"]) for row in db.execute("SELECT payload FROM topics ORDER BY rowid")
            ]

    def update_topic(self, id, payload):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload FROM topics WHERE id=?", (id,)).fetchone()
            if row is None:
                raise KeyError(id)
            old = json.loads(row["payload"])
            data = TopicInput.model_validate(
                {**{k: old[k] for k in TopicInput.model_fields}, **payload}
            ).model_dump()
            data.update(id=id, revision=old["revision"] + 1, created_at=old["created_at"], updated_at=now())
            db.execute("UPDATE topics SET payload=? WHERE id=?", (dumps(data), id))
        return data

    def create_run(self, topic_id, mode, idempotency_key=None):
        if mode not in {"live", "fixture"}:
            raise ValueError("Invalid mode")
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 200
        ):
            raise ValueError("Invalid idempotency key")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload FROM topics WHERE id=?", (topic_id,)).fetchone()
            if row is None:
                raise KeyError(topic_id)
            if idempotency_key:
                existing = db.execute(
                    "SELECT id FROM runs WHERE topic_id=? AND idempotency_key=?", (topic_id, idempotency_key)
                ).fetchone()
                if existing:
                    return self.get_run(existing["id"])
            active = db.execute(
                "SELECT id FROM runs WHERE topic_id=? AND status IN ('queued','running','stopping','interrupted')",
                (topic_id,),
            ).fetchone()
            if active:
                raise RuntimeError("Topic has active run: " + active["id"])
            source = {"provider": "tavily", "feed_urls": []}
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p1_sources'").fetchone():
                saved_source = db.execute("SELECT payload FROM p1_sources WHERE topic_id=?", (topic_id,)).fetchone()
                if saved_source:
                    source = json.loads(saved_source[0])
            data = {
                "id": uid(),
                "topic_id": topic_id,
                "mode": mode,
                "status": "queued",
                "phase": "planning",
                "config_snapshot": json.loads(row["payload"]),
                "search_source": source,
                "stop_reason": None,
                "created_at": now(),
                "started_at": None,
                "ended_at": None,
                "heartbeat_at": None,
                "last_error": None,
                "budget": {
                    "search_calls": 0,
                    "read_calls": 0,
                    "model_calls": 0,
                    "elapsed_seconds": 0,
                    "no_progress": 0,
                    "tokens": None,
                    "cost": None,
                },
            }
            db.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?)",
                (data["id"], topic_id, "queued", idempotency_key, dumps(data)),
            )
        return self.get_run(data["id"])

    def get_run(self, id):
        with self.connection() as db:
            row = db.execute("SELECT payload FROM runs WHERE id=?", (id,)).fetchone()
            if row is None:
                raise KeyError(id)
            data = json.loads(row["payload"])
            counters = {key: 0 for key in OUTCOMES}
            for result in db.execute(
                "SELECT outcome,COUNT(*) n FROM run_items WHERE run_id=? GROUP BY outcome", (id,)
            ):
                counters[result["outcome"]] = result["n"]
            counters["pending"] = db.execute(
                "SELECT COUNT(*) FROM candidates WHERE run_id=? AND id NOT IN (SELECT candidate_id FROM run_items WHERE run_id=?)",
                (id, id),
            ).fetchone()[0]
        data["counters"] = counters
        return data

    def list_runs(self, topic_id=None):
        if topic_id is not None:
            self.get_topic(topic_id)
        with self.connection() as db:
            rows = db.execute(
                "SELECT id FROM runs" + (" WHERE topic_id=?" if topic_id else "") + " ORDER BY rowid DESC",
                (topic_id,) if topic_id else (),
            ).fetchall()
        return [self.get_run(row["id"]) for row in rows]

    def update_run(self, id, **changes):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload FROM runs WHERE id=?", (id,)).fetchone()
            if row is None:
                raise KeyError(id)
            data = json.loads(row["payload"])
            data.update(changes)
            data.pop("counters", None)
            db.execute("UPDATE runs SET payload=?,status=? WHERE id=?", (dumps(data), data["status"], id))
        return self.get_run(id)

    def event(self, run_id, type, payload=None):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            seq = db.execute(
                "SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE run_id=?", (run_id,)
            ).fetchone()[0]
            db.execute(
                "INSERT INTO events VALUES (?,?,?,?,?)", (run_id, seq, type, now(), dumps(payload or {}))
            )
        return seq

    def list_events(self, run_id, after_seq=0, limit=100):
        self.get_run(run_id)
        if not isinstance(after_seq, int) or after_seq < 0 or not 1 <= limit <= 1000:
            raise ValueError("Invalid event pagination")
        with self.connection() as db:
            rows = db.execute(
                "SELECT * FROM events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
                (run_id, after_seq, limit),
            ).fetchall()
        return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]

    def add_candidate(self, run_id, hit, query, canonical_url):
        data = {
            "id": uid(),
            "url": hit["url"],
            "canonical_url": canonical_url,
            "title": str(hit.get("title", ""))[:500],
            "snippet": str(hit.get("snippet", ""))[:4000],
            "search_query": query,
            "read_status": "pending",
            "document": None,
            "outcome": None,
            "reason": None,
            "run_id": run_id,
        }
        with self.connection() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO candidates VALUES (?,?,?,?)",
                (data["id"], run_id, canonical_url, dumps(data)),
            )
            return bool(cursor.rowcount)

    def list_candidates(self, run_id):
        with self.connection() as db:
            return [
                json.loads(row["payload"])
                for row in db.execute(
                    "SELECT payload FROM candidates WHERE run_id=? ORDER BY rowid", (run_id,)
                )
            ]

    def candidate(self, run_id, candidate_id):
        with self.connection() as db:
            row = db.execute(
                "SELECT payload FROM candidates WHERE id=? AND run_id=?", (candidate_id, run_id)
            ).fetchone()
        if row is None:
            raise ValueError("Candidate does not belong to this run")
        return json.loads(row["payload"])

    def update_candidate(self, run_id, candidate_id, **changes):
        data = self.candidate(run_id, candidate_id)
        data.update(changes)
        with self.connection() as db:
            db.execute(
                "UPDATE candidates SET payload=? WHERE id=? AND run_id=?", (dumps(data), candidate_id, run_id)
            )
        return data

    def begin_note_attempt(self, run_id, candidate_id, draft):
        """Reserve an include attempt and atomically reopen only a failed review.

        Runtime checkpoints its clock before entry. No budget is reset here, and
        the queued snapshot and counter survive interruption together.
        """
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload FROM runs WHERE id=?", (run_id,)).fetchone()
            run = json.loads(row["payload"])
            row = db.execute("SELECT payload FROM candidates WHERE id=? AND run_id=?",
                             (candidate_id, run_id)).fetchone()
            if row is None:
                return "invalid_candidate"
            candidate = json.loads(row["payload"])
            if run["status"] != "running" or self._cancel_requested(db, run_id):
                return "run_inactive"
            if db.execute("SELECT 1 FROM archive_intents WHERE run_id=? AND candidate_id=?",
                          (run_id, candidate_id)).fetchone():
                return "already_decided"
            revision = note_revision_state(candidate)
            if revision["attempts"] >= 3:
                return "revision_limit"
            latest = (candidate.get("note_reviews") or [{}])[-1].get("review", {})
            if candidate["outcome"] and not revision["allowed"]:
                return "already_decided"
            if not candidate["outcome"] and latest.get("stage") == "unavailable":
                return "already_decided"
            budget = run["budget"]
            limits = budget["limits"]
            if (budget["elapsed_seconds"] >= limits["max_seconds"]
                    or budget["no_progress"] >= limits["max_no_progress"]
                    or (revision["attempts"] and run["mode"] == "live"
                        and budget["model_calls"] >= limits["max_model_calls"])):
                return "revision_budget"
            item = db.execute("SELECT outcome FROM run_items WHERE run_id=? AND candidate_id=?",
                              (run_id, candidate_id)).fetchone()
            if item and (item["outcome"] != "needs_review" or not revision["allowed"]):
                return "already_decided"
            if candidate["outcome"]:
                db.execute("DELETE FROM run_items WHERE run_id=? AND candidate_id=? AND outcome='needs_review'",
                           (run_id, candidate_id))
                candidate.update(outcome=None, reason=None, document_id=None)
            candidate["note_attempts"] = revision["attempts"] + 1
            candidate.setdefault("note_reviews", []).append({
                "draft": draft, "review": {"stage": "queued", "status": "pending"}, "created_at": now(),
            })
            db.execute("UPDATE candidates SET payload=? WHERE id=? AND run_id=?",
                       (dumps(candidate), candidate_id, run_id))
        return "accepted"

    def save_note_review(self, run_id, candidate_id, draft, review):
        """Append an already-redacted draft/review snapshot without archiving it."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT payload FROM candidates WHERE id=? AND run_id=?", (candidate_id, run_id)
            ).fetchone()
            if row is None:
                raise ValueError("Candidate does not belong to this run")
            candidate = json.loads(row["payload"])
            entry = {"draft": draft, "review": review, "created_at": now()}
            candidate.setdefault("note_reviews", []).append(entry)
            db.execute(
                "UPDATE candidates SET payload=? WHERE id=? AND run_id=?",
                (dumps(candidate), candidate_id, run_id),
            )
        return entry

    @staticmethod
    def _item(db, run_id, candidate_id, outcome, reason, document_id=None, version_id=None):
        if outcome not in OUTCOMES:
            raise ValueError("Invalid outcome")
        item = {
            "run_id": run_id,
            "candidate_id": candidate_id,
            "outcome": outcome,
            "reason": reason,
            "document_id": document_id,
            "version_id": version_id,
        }
        db.execute(
            "INSERT OR IGNORE INTO run_items VALUES (?,?,?,?)", (run_id, candidate_id, outcome, dumps(item))
        )
        row = db.execute(
            "SELECT payload FROM candidates WHERE id=? AND run_id=?", (candidate_id, run_id)
        ).fetchone()
        candidate = json.loads(row["payload"])
        candidate.update(outcome=outcome, reason=reason, document_id=document_id)
        db.execute("UPDATE candidates SET payload=? WHERE id=?", (dumps(candidate), candidate_id))
        return item

    def record_outcome(self, run_id, candidate_id, outcome, reason):
        with self.connection() as db:
            return self._item(db, run_id, candidate_id, outcome, reason)

    def list_documents(self, topic_id, query=""):
        self.get_topic(topic_id)
        with self.connection() as db:
            rows = db.execute(
                "SELECT d.payload document,td.payload membership FROM documents d JOIN topic_documents td ON d.id=td.document_id WHERE td.topic_id=? ORDER BY td.rowid",
                (topic_id,),
            ).fetchall()
        values = [{**json.loads(row["document"]), **json.loads(row["membership"])} for row in rows]
        return [item for item in values if query.casefold() in dumps(item).casefold()]

    def get_document(self, document_id, topic_id):
        docs = [d for d in self.list_documents(topic_id) if d["id"] == document_id]
        if not docs:
            raise KeyError(document_id)
        data = docs[0]
        with self.connection() as db:
            data["versions"] = [
                json.loads(row["payload"])
                for row in db.execute(
                    "SELECT payload FROM document_versions WHERE document_id=? ORDER BY rowid", (document_id,)
                )
            ]
            data["aliases"] = [
                row["canonical_url"]
                for row in db.execute(
                    "SELECT canonical_url FROM document_aliases WHERE document_id=? ORDER BY rowid",
                    (document_id,),
                )
            ]
        data["evidence"] = data["note"]["evidence"]
        return data

    def write_artifact(self, relative, text):
        target = self.data_dir / relative
        if not target.resolve().is_relative_to(self.data_dir):
            raise ValueError("Export path escapes data directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".topicwatch-", dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @staticmethod
    def markdown_text(value):
        text = html.escape(str(value))
        for char in ("\\", "`", "*", "_", "[", "]", "#", "!"):
            text = text.replace(char, "\\" + char)
        return text

    def _render_note(self, note, document, mode):
        escape = self.markdown_text
        lines = [
            f"# {escape(note['title'])}",
            "",
            f"Mode: {mode}",
            "",
            f"Source: {escape(document['url'])}",
            f"Final URL: {escape(document['final_url'])}",
            "",
            f"Decision: {escape(note['reason'])}",
            "",
            "## Summary",
        ]
        for section in ("summary", "key_points"):
            if section == "key_points":
                lines += ["", "## Key points"]
            lines += [
                f"- {escape(item['text'])} ({', '.join(escape(e) for e in item['evidence_ids'])})"
                for item in note[section]
            ]
        lines += ["", "## Evidence"]
        for evidence in note["evidence"]:
            page = f" page {evidence['page']}" if evidence.get("page") else ""
            lines += [
                f"- {escape(evidence['id'])}: {escape(evidence['paragraph_id'])}{page}: {escape(evidence['quote'])}"
            ]
        lines += ["", "## Limitations", "- Evidence confirms source wording, not independent factual truth."]
        lines += [f"- {escape(item)}" for item in note["limitations"]]
        return "\n".join(lines) + "\n"

    def cancel_requested(self, run_id):
        with self.connection() as db:
            return self._cancel_requested(db, run_id)

    @staticmethod
    def _cancel_requested(db, run_id):
        return bool(db.execute(
            """SELECT 1 FROM runs WHERE id=? AND (
                status IN ('stopping','cancelled') OR
                EXISTS (SELECT 1 FROM events WHERE run_id=runs.id AND type='cancel_requested')
            )""", (run_id,)
        ).fetchone())

    def archive(self, run_id, candidate_id, note):
        from .security.urls import canonicalize_url

        run = self.get_run(run_id)
        candidate = self.candidate(run_id, candidate_id)
        if candidate["outcome"]:
            return candidate["outcome"]
        document = candidate["document"]
        canonical = canonicalize_url(document["final_url"])
        normalized = " ".join(unicodedata.normalize("NFKC", document["body"]).split())
        content_hash = hashlib.sha256(normalized.encode()).hexdigest()
        snapshot_key = self._snapshot_key(document)
        aliases = sorted({candidate["canonical_url"], canonical})
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            status = db.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()[0]
            if status != "running" or self._cancel_requested(db, run_id):
                raise RuntimeError("Run is not accepting archives")
            row = db.execute(
                "SELECT document_id FROM document_aliases WHERE canonical_url IN (?,?) ORDER BY canonical_url=? DESC LIMIT 1",
                (candidate["canonical_url"], canonical, canonical),
            ).fetchone()
            split_from = replacement = None
            if row:
                remaining = [r[0] for r in db.execute(
                    "SELECT canonical_url FROM document_aliases WHERE document_id=? ORDER BY canonical_url",
                    (row["document_id"],),
                ) if r[0] not in aliases]
                current = db.execute(
                    """SELECT v.content_hash FROM document_versions v JOIN archive_intents ai
                       ON json_extract(ai.payload,'$.version_id')=v.id
                       WHERE v.document_id=? AND ai.state='committed' ORDER BY ai.rowid DESC LIMIT 1""",
                    (row["document_id"],),
                ).fetchone()
                if remaining and current and current["content_hash"] != content_hash:
                    split_from = row["document_id"]
                    prior_url = db.execute("SELECT canonical_url FROM documents WHERE id=?", (split_from,)).fetchone()[0]
                    replacement = remaining[0] if prior_url in aliases else None
                    row = None
            if row is None and split_from is None:
                row = db.execute(
                    """SELECT v.document_id FROM document_versions v
                       JOIN archive_intents ai ON json_extract(ai.payload,'$.version_id')=v.id
                       WHERE v.content_hash=? AND ai.state='committed'
                       AND EXISTS (SELECT 1 FROM document_aliases WHERE document_id=v.document_id)
                       AND ai.rowid=(SELECT MAX(latest.rowid) FROM archive_intents latest
                           WHERE latest.state='committed'
                           AND json_extract(latest.payload,'$.document_id')=v.document_id)
                       ORDER BY ai.rowid LIMIT 1""",
                    (content_hash,),
                ).fetchone()
            document_id = row["document_id"] if row else uid()
            member = db.execute(
                "SELECT payload FROM topic_documents WHERE topic_id=? AND document_id=?",
                (run["topic_id"], document_id),
            ).fetchone()
            old = json.loads(member["payload"]) if member else None
            outcome = "updated" if old else "new"
            if outcome == "new" and run["counters"]["new"] >= run["config_snapshot"]["max_new_items"]:
                self._item(db, run_id, candidate_id, "needs_review", "New-item limit reached")
                return "needs_review"
            if row is None:
                info = {
                    "id": document_id,
                    "canonical_url": canonical,
                    "url": document["url"],
                    "final_url": document["final_url"],
                    "source_domain": urlsplit(canonical).hostname,
                    "title": note["title"],
                    "created_at": now(),
                }
                # Reserve only an internal identity until the intent commits.
                # Cancelled new documents must not occupy a public URL on retry.
                reserved_url = "pending:" + document_id
                db.execute("INSERT INTO documents VALUES (?,?,?)", (document_id, reserved_url, dumps(info)))
            version = db.execute(
                "SELECT id,payload FROM document_versions WHERE document_id=? AND snapshot_key=?",
                (document_id, snapshot_key),
            ).fetchone()
            version_id = version["id"] if version else uid()
            body_path = f"sources/{document_id}/{version_id}/body.txt"
            metadata = {
                "id": version_id,
                "document_id": document_id,
                "content_hash": content_hash,
                "extractor_version": self._extractor_version(document),
                "snapshot_key": snapshot_key,
                "normalization_version": "unicode-nfkc-whitespace-v1",
                "body_path": body_path,
                "metadata": document.get("metadata", {}),
                "paragraphs": document["paragraphs"],
                "fetched_at": now(),
                "final_url": document["final_url"],
                "limitations": document.get("limitations", []),
            }
            if version is None:
                db.execute(
                    "INSERT INTO document_versions VALUES (?,?,?,?,?)",
                    (version_id, document_id, content_hash, dumps(metadata), snapshot_key),
                )
            else:
                metadata = json.loads(version["payload"])
            note = validate_note(note, metadata)
            if old and old["current_version_id"] == version_id:
                self._bind_aliases(db, {"document_id": document_id, "aliases": aliases})
                old["last_read_at"] = now()
                db.execute(
                    "UPDATE topic_documents SET payload=? WHERE topic_id=? AND document_id=?",
                    (dumps(old), run["topic_id"], document_id),
                )
                self._item(db, run_id, candidate_id, "duplicate", note["reason"], document_id, version_id)
                return "duplicate"
            membership = {
                "topic_id": run["topic_id"],
                "document_id": document_id,
                "current_version_id": version_id,
                "note": note,
                "note_revision": old["note_revision"] + 1 if old else 1,
                "archived_at": now(),
                "first_archived_at": old.get("first_archived_at", old["archived_at"]) if old else now(),
                "last_read_at": now(),
                "author": document.get("metadata", {}).get("author"),
                "published_date": document.get("metadata", {}).get("published_date"),
                "type": document.get("metadata", {}).get("type", "unknown"),
                "language": document.get("metadata", {}).get("language", "unknown"),
                "title": note["title"],
                "decision": note["decision"],
                "reason": note["reason"],
            }
            files = {
                body_path: document["body"],
                f"sources/{document_id}/{version_id}/metadata.json": dumps(metadata),
                f"topics/{run['topic_id']}/notes/{document_id}.md": self._render_note(
                    note, document, run["mode"]
                ),
            }
            intent = {
                "run_id": run_id,
                "candidate_id": candidate_id,
                "topic_id": run["topic_id"],
                "document_id": document_id,
                "version_id": version_id,
                "membership": membership,
                "outcome": outcome,
                "reason": note["reason"],
                "files": files,
                "aliases": aliases,
                "canonical_url": canonical,
                "split_from": split_from,
                "replacement_canonical_url": replacement,
            }
            intent_id = uid()
            db.execute(
                "INSERT INTO archive_intents VALUES (?,?,?,?,?)",
                (intent_id, run_id, candidate_id, "pending", dumps(intent)),
            )
        self.commit_intent(intent_id)
        return outcome

    @staticmethod
    def _bind_aliases(db, intent):
        affected = {intent["document_id"]}
        if intent.get("split_from"):
            affected.add(intent["split_from"])
        for alias in intent.get("aliases", []):
            prior = db.execute("SELECT document_id FROM document_aliases WHERE canonical_url=?", (alias,)).fetchone()
            if prior:
                affected.add(prior["document_id"])
            db.execute(
                "INSERT INTO document_aliases VALUES (?,?) ON CONFLICT(canonical_url) DO UPDATE SET document_id=excluded.document_id",
                (alias, intent["document_id"]),
            )
        # Alias ownership is authoritative. Reconcile labels in the same commit,
        # retaining unaliased documents as history without reserving public URLs.
        planned = {}
        while affected:
            document_id = affected.pop()
            if document_id in planned:
                continue
            info = json.loads(db.execute("SELECT payload FROM documents WHERE id=?", (document_id,)).fetchone()[0])
            aliases = [r[0] for r in db.execute(
                "SELECT canonical_url FROM document_aliases WHERE document_id=? ORDER BY canonical_url", (document_id,)
            )]
            canonical = info["canonical_url"] if info["canonical_url"] in aliases else (
                aliases[0] if aliases else "retired:" + document_id
            )
            holder = db.execute("SELECT id FROM documents WHERE canonical_url=?", (canonical,)).fetchone()
            if holder and holder["id"] != document_id:
                affected.add(holder["id"])
            if aliases:
                info.update(canonical_url=canonical, url=canonical, final_url=canonical,
                            source_domain=urlsplit(canonical).hostname)
            planned[document_id] = (canonical, dumps(info))
        # Release all affected keys first so swaps and legacy conflicts are safe.
        for document_id in planned:
            db.execute("UPDATE documents SET canonical_url=? WHERE id=?", ("pending:" + document_id, document_id))
        for document_id, (canonical, payload) in planned.items():
            db.execute("UPDATE documents SET canonical_url=?,payload=? WHERE id=?", (canonical, payload, document_id))

    def commit_intent(self, intent_id, recovery=False):
        with self.connection() as db:
            row = db.execute("SELECT * FROM archive_intents WHERE id=?", (intent_id,)).fetchone()
            cancelled = self._cancel_requested(db, row["run_id"])
        intent = json.loads(row["payload"])
        if row["state"] != "pending":
            return
        if cancelled:
            self.abort_intent(intent_id, intent)
            return
        if not recovery and self.get_run(intent["run_id"])["status"] != "running":
            return
        for path, text in intent["files"].items():
            self.write_artifact(path, text)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            cancelled = self._cancel_requested(db, intent["run_id"])
            if cancelled:
                pass  # Restore the prior export after releasing this transaction.
            elif (
                not recovery
                and db.execute("SELECT status FROM runs WHERE id=?", (intent["run_id"],)).fetchone()[0]
                != "running"
            ):
                return
            else:
                self._bind_aliases(db, intent)
                db.execute(
                    "INSERT INTO topic_documents VALUES (?,?,?) ON CONFLICT(topic_id,document_id) DO UPDATE SET payload=excluded.payload",
                    (intent["topic_id"], intent["document_id"], dumps(intent["membership"])),
                )
                self._item(
                    db,
                    intent["run_id"],
                    intent["candidate_id"],
                    intent["outcome"],
                    intent["reason"],
                    intent["document_id"],
                    intent["version_id"],
                )
                db.execute("UPDATE archive_intents SET state='committed' WHERE id=?", (intent_id,))
        if cancelled:
            self.abort_intent(intent_id, intent)
            return
        self.event(
            intent["run_id"],
            "archive_committed",
            {k: intent[k] for k in ("candidate_id", "document_id", "version_id", "outcome")},
        )

    def abort_intent(self, intent_id, intent):
        # A cancelled pending archive must never be resurrected by crash recovery.
        note_path = f"topics/{intent['topic_id']}/notes/{intent['document_id']}.md"
        with self.connection() as db:
            prior = db.execute(
                "SELECT payload FROM archive_intents WHERE state='committed' AND json_extract(payload,'$.topic_id')=? AND json_extract(payload,'$.document_id')=? ORDER BY rowid DESC LIMIT 1",
                (intent["topic_id"], intent["document_id"]),
            ).fetchone()
        if prior:
            self.write_artifact(note_path, json.loads(prior["payload"])["files"][note_path])
        else:
            target = self.data_dir / note_path
            if not target.resolve().is_relative_to(self.data_dir):
                raise ValueError("Export path escapes data directory")
            target.unlink(missing_ok=True)
        with self.connection() as db:
            db.execute("UPDATE archive_intents SET state='aborted' WHERE id=?", (intent_id,))

    def recover_intents(self):
        with self.connection() as db:
            rows = db.execute(
                "SELECT id FROM archive_intents WHERE state='pending' ORDER BY rowid"
            ).fetchall()
        for row in rows:
            self.commit_intent(row["id"], recovery=True)

    def get_results(self, run_id):
        run = self.get_run(run_id)
        with self.connection() as db:
            items = [
                json.loads(row["payload"])
                for row in db.execute(
                    "SELECT payload FROM run_items WHERE run_id=? ORDER BY rowid", (run_id,)
                )
            ]
            notes = {
                row["candidate_id"]: json.loads(row["payload"])["membership"]["note"]
                for row in db.execute(
                    "SELECT candidate_id,payload FROM archive_intents WHERE run_id=? AND state='committed'",
                    (run_id,),
                )
            }
        candidates = {item["id"]: item for item in self.list_candidates(run_id)}
        for candidate in candidates.values():
            candidate.setdefault("note_reviews", [])
        for item in items:
            item["note_reviews"] = candidates[item["candidate_id"]]["note_reviews"]
            item["summary"] = notes.get(item["candidate_id"], {}).get("summary", [])
            item["note_path"] = (
                f"topics/{run['topic_id']}/notes/{item['document_id']}.md" if item["document_id"] else None
            )
            item.update(
                url=candidates[item["candidate_id"]]["url"], title=candidates[item["candidate_id"]]["title"]
            )
        return {
            **run,
            "items": items,
            "pending": [c for c in candidates.values() if not c["outcome"]],
            "app_version": "0.1.0",
            "limitations": ["Evidence quotes are not independent factual verification."],
            "trace_path": f"runs/{run_id}/trace.jsonl",
        }

    def get_brief(self, run_id):
        data = self.get_results(run_id)
        lines = [
            "# 本次阅读简报",
            "",
            f"Mode: {data['mode']}",
            f"Status: {data['status']}",
            f"Stop reason: {self.markdown_text(data['stop_reason'] or 'In progress')}",
            "",
            ", ".join(f"{name}: {count}" for name, count in data["counters"].items()),
            "",
        ]
        if not data["counters"]["new"] and not data["counters"]["updated"]:
            lines.append("本次未发现新增或更新")
        for item in data["items"]:
            lines.append(
                f"- {item['outcome']}: {self.markdown_text(item['title'])} — {self.markdown_text(item['url'])}: {self.markdown_text(item['reason'])}"
            )
            lines.extend(f"  - {self.markdown_text(claim['text'])}" for claim in item["summary"])
        return "\n".join(lines) + "\n"

    def export_run(self, run_id):
        run = self.get_run(run_id)
        self.write_artifact(f"runs/{run_id}/brief.md", self.get_brief(run_id))
        self.write_artifact(f"runs/{run_id}/results.json", dumps(self.get_results(run_id)))
        with self.connection() as db:
            events = [
                {**dict(row), "payload": json.loads(row["payload"])}
                for row in db.execute("SELECT * FROM events WHERE run_id=? ORDER BY seq", (run_id,))
            ]
        self.write_artifact(f"runs/{run_id}/trace.jsonl", "\n".join(dumps(event) for event in events) + "\n")
        documents = self.list_documents(run["topic_id"])
        index = "# " + self.markdown_text(run["config_snapshot"]["title"]) + "\n\n"
        index += (
            "\n".join(f"- [{self.markdown_text(doc['title'])}](notes/{doc['id']}.md)" for doc in documents)
            + "\n"
        )
        self.write_artifact(f"topics/{run['topic_id']}/index.md", index)
