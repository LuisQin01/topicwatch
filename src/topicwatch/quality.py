"""Bounded link availability checks and explicitly attributed quality annotations."""

import asyncio
import json
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx
from pydantic import BaseModel, ConfigDict, Field

from .security.network import SafeTransport
from .security.proxy import PublicProxyTransport
from .security.urls import validate_public_url
from .store import dumps, now, uid


class Annotation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    labels: list[str] = Field(default_factory=list, max_length=8)
    note: str = Field(default="", max_length=1000)


USER_LABELS = {"primary_source", "peer_reviewed", "official_documentation", "needs_verification", "outdated"}


class QualityService:
    def __init__(self, store, settings, *, transport=None):
        self.store, self.settings, self.transport = store, settings, transport
        self._locks = {}
        with store.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS p1_quality (
                    topic_id TEXT NOT NULL REFERENCES topics(id),
                    document_id TEXT NOT NULL REFERENCES documents(id),
                    payload TEXT NOT NULL, PRIMARY KEY(topic_id, document_id)
                );
                CREATE TABLE IF NOT EXISTS p1_link_jobs (
                    id TEXT PRIMARY KEY, topic_id TEXT NOT NULL REFERENCES topics(id), payload TEXT NOT NULL
                );
            """)

    def _saved(self, topic_id, document_id):
        with self.store.connection() as db:
            row = db.execute("SELECT payload FROM p1_quality WHERE topic_id=? AND document_id=?",
                             (topic_id, document_id)).fetchone()
        return json.loads(row[0]) if row else {}

    def history(self, topic_id):
        self.store.get_topic(topic_id)
        with self.store.connection() as db:
            rows = db.execute("SELECT payload FROM p1_link_jobs WHERE topic_id=? ORDER BY rowid DESC LIMIT 10",
                              (topic_id,)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def _save(self, topic_id, document_id, key, value):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload FROM p1_quality WHERE topic_id=? AND document_id=?",
                             (topic_id, document_id)).fetchone()
            payload = json.loads(row[0]) if row else {}
            payload[key] = value
            db.execute("INSERT OR REPLACE INTO p1_quality VALUES (?,?,?)",
                       (topic_id, document_id, dumps(payload)))

    def describe(self, topic_id, document_id):
        doc = self.store.get_document(document_id, topic_id)
        version = next(v for v in doc["versions"] if v["id"] == doc["current_version_id"])
        metadata = version.get("metadata", {})
        labels = ["source_not_independently_verified"]
        for field in ("author", "published_date"):
            labels.append(field + ("_provided" if metadata.get(field) else "_missing"))
        if metadata.get("user_uploaded"):
            labels.append("local_upload")
        if version.get("limitations") or doc["note"].get("limitations"):
            labels.append("has_limitations")
        saved = self._saved(topic_id, document_id)
        for value in saved.values():
            value["stale"] = value.get("version_id") != doc["current_version_id"]
        link = saved.get("link")
        if link and not link["stale"] and link["status"] == "unavailable":
            labels.append("link_unavailable")
        return {"document_id": document_id, "version_id": doc["current_version_id"],
                "automatic_labels": labels, "link": link, "annotation": saved.get("annotation"),
                "disclaimer": "Labels describe metadata or user judgments, not verified source truth."}

    def annotate(self, topic_id, document_id, payload):
        doc = self.store.get_document(document_id, topic_id)
        parsed = Annotation.model_validate(payload).model_dump()
        if any(label not in USER_LABELS for label in parsed["labels"]):
            raise ValueError("Unknown quality label")
        from .providers.protocol import redact

        value = redact({**parsed, "labels": sorted(set(parsed["labels"])), "attribution": "user",
                        "updated_at": now(), "version_id": doc["current_version_id"]},
                       (self.settings.llm_api_key, self.settings.search_api_key))
        self._save(topic_id, document_id, "annotation", value)
        return self.describe(topic_id, document_id)

    async def check_links(self, topic_id):
        topic = self.store.get_topic(topic_id)
        lock = self._locks.setdefault(topic_id, asyncio.Lock())
        if lock.locked():
            raise RuntimeError("Link check already running")
        async with lock:
            documents = self.store.list_documents(topic_id)
            documents.sort(key=lambda d: self._saved(topic_id, d["id"]).get("link", {}).get("checked_at", ""))
            report = {"id": uid(), "topic_id": topic_id, "status": "running", "started_at": now(),
                      "checked": 0, "requests": 0, "max_requests": 20, "max_documents": 10,
                      "remaining": max(0, len(documents) - 10), "items": []}
            with self.store.connection() as db:
                db.execute("INSERT INTO p1_link_jobs VALUES (?,?,?)", (report["id"], topic_id, dumps(report)))
            try:
                if self.settings.mode == "fixture" and self.transport is None:
                    report["status"] = "not_run_fixture"
                    return report
                transport = self.transport or (PublicProxyTransport(self.settings.proxy_url)
                                                if self.settings.proxy_url else SafeTransport())
                async with httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False,
                                            timeout=10, headers={"Accept-Encoding": "identity"}) as client:
                    async with asyncio.timeout(60):
                        for doc in documents[:10]:
                            result = await self._probe(client, doc, topic["allowed_domains"], report)
                            task = asyncio.current_task()
                            if task and task.cancelling():
                                raise asyncio.CancelledError
                            if result["status"] == "not_checked_budget":
                                report["status"] = "budget_exhausted"
                                break
                            result.update(checked_at=now(), version_id=doc["current_version_id"])
                            self._save(topic_id, doc["id"], "link", result)
                            report["items"].append({"document_id": doc["id"], **result})
                            report["checked"] += 1
                        else:
                            report["status"] = "completed"
            except asyncio.CancelledError:
                report["status"] = "cancelled"
                raise
            except TimeoutError:
                report["status"] = "budget_exhausted"
            except Exception as exc:  # noqa: BLE001 -- persist safe errors, never raw network payloads
                report.update(status="failed", error=type(exc).__name__)
            finally:
                report["ended_at"] = now()
                report["remaining"] = len(documents) - report["checked"]
                with self.store.connection() as db:
                    db.execute("UPDATE p1_link_jobs SET payload=? WHERE id=?", (dumps(report), report["id"]))
            return report

    async def _probe(self, client, doc, allowed_domains, report):
        current = doc.get("canonical_url") or doc["url"]
        if urlsplit(current).hostname == "imports.topicwatch.invalid":
            return {"status": "local_upload", "http_status": None}
        try:
            for hop in range(6):
                current = validate_public_url(current, allowed_domains)
                if report["requests"] >= report["max_requests"]:
                    return {"status": "not_checked_budget", "http_status": None}
                report["requests"] += 1
                # Only response headers are needed; close without downloading a page/PDF.
                async with client.stream("GET", current) as response:
                    status = response.status_code
                    if status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location or hop == 5:
                            return {"status": "unknown", "http_status": status}
                        current = urljoin(current, location)
                        continue
                    category = ("reachable" if 200 <= status < 300 else
                                "unavailable" if status in {404, 410} else
                                "restricted" if status in {401, 403} else "unknown")
                    return {"status": category, "http_status": status}
        except (ValueError, httpx.HTTPError, httpcore.NetworkError,
                httpcore.TimeoutException, httpcore.ProtocolError):
            return {"status": "unknown", "http_status": None}
        return {"status": "unknown", "http_status": None}
