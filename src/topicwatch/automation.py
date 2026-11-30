"""Local application-lifetime schedules and durable in-app reminders."""
import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from .providers.protocol import redact


class Automation:
    """One due topic per tick; the host starts Runtime before starting Automation.

    Close Automation before Runtime. Calls and configuration mutations belong to
    the application's event loop. Link checks may take up to 65 seconds; the
    background loop polls every 30 seconds when no callback is in progress.
    Interrupted dispatches retain their durable key until acknowledged.
    """

    POLL_SECONDS = 30
    LINK_TIMEOUT_SECONDS = 65

    def __init__(self, store, runtime, settings, *, check_links=None, clock=None):
        self.store = store
        self.runtime = runtime
        self.settings = settings
        self.check_links = check_links
        self.clock = clock or (lambda: datetime.now(UTC))
        self._tick_lock = asyncio.Lock()
        self._closed = False
        self._worker = None
        self._ticks = set()
        with store.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS p1_automation_schedules (
                    topic_id TEXT PRIMARY KEY REFERENCES topics(id) ON DELETE CASCADE,
                    enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
                    interval_minutes INTEGER NOT NULL DEFAULT 1440
                        CHECK(interval_minutes BETWEEN 15 AND 525600),
                    check_links INTEGER NOT NULL DEFAULT 0 CHECK(check_links IN (0,1)),
                    next_run_at TEXT,
                    last_run_id TEXT REFERENCES runs(id),
                    last_error TEXT,
                    pending_key TEXT,
                    revision INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS p1_automation_reminders (
                    id TEXT PRIMARY KEY,
                    topic_id TEXT NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
                    title TEXT NOT NULL, due_at TEXT NOT NULL, created_at TEXT NOT NULL,
                    acknowledged_at TEXT
                );
                CREATE INDEX IF NOT EXISTS p1_automation_reminders_topic
                    ON p1_automation_reminders(topic_id, due_at);
            """)

    def get_schedule(self, topic_id):
        self.store.get_topic(topic_id)
        with self.store.connection() as db:
            row = db.execute(
                "SELECT * FROM p1_automation_schedules WHERE topic_id=?", (topic_id,)
            ).fetchone()
        if row is None:
            return {"topic_id": topic_id, "enabled": False, "interval_minutes": 1440,
                    "check_links": False, "next_run_at": None, "last_run_id": None, "last_error": None}
        return {key: bool(row[key]) if key in {"enabled", "check_links"} else row[key]
                for key in ("topic_id", "enabled", "interval_minutes", "check_links", "next_run_at",
                            "last_run_id", "last_error")}

    @staticmethod
    def _utc(value):
        if not isinstance(value, str) or len(value) > 64 or "T" not in value:
            raise ValueError("Expected a UTC ISO timestamp")
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            raise ValueError("Expected a UTC ISO timestamp") from None
        if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
            raise ValueError("Expected a UTC ISO timestamp")
        return parsed.astimezone(UTC).isoformat()

    def set_schedule(self, topic_id, payload):
        old = self.get_schedule(topic_id)
        fields = {"enabled", "interval_minutes", "check_links", "next_run_at"}
        if not isinstance(payload, dict) or payload.keys() - fields:
            raise ValueError("Invalid schedule fields")
        data = {**old, **payload}
        if type(data["enabled"]) is not bool or type(data["check_links"]) is not bool:
            raise ValueError("Schedule flags must be booleans")
        interval = data["interval_minutes"]
        if type(interval) is not int or not 15 <= interval <= 525600:
            raise ValueError("Interval must be an integer from 15 to 525600 minutes")
        if data["next_run_at"] is not None:
            data["next_run_at"] = self._utc(data["next_run_at"])
        if data["enabled"] and data["next_run_at"] is None:
            data["next_run_at"] = (self.clock() + timedelta(minutes=data["interval_minutes"])).isoformat()
        with self.store.connection() as db:
            db.execute("""
                INSERT INTO p1_automation_schedules
                    (topic_id, enabled, interval_minutes, check_links, next_run_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(topic_id) DO UPDATE SET enabled=excluded.enabled,
                    interval_minutes=excluded.interval_minutes, check_links=excluded.check_links,
                    next_run_at=excluded.next_run_at, revision=revision+1
            """, (topic_id, data["enabled"], data["interval_minutes"], data["check_links"], data["next_run_at"]))
        return self.get_schedule(topic_id)

    def _reminder(self, row):
        result = dict(row)
        result["acknowledged"] = result["acknowledged_at"] is not None
        result["due"] = not result["acknowledged"] and datetime.fromisoformat(result["due_at"]) <= self.clock()
        return result

    def add_reminder(self, topic_id, payload):
        self.store.get_topic(topic_id)
        if not isinstance(payload, dict) or payload.keys() != {"title", "due_at"}:
            raise ValueError("Reminder requires title and due_at")
        title = payload["title"]
        if not isinstance(title, str) or not title.strip() or len(title) > 200:
            raise ValueError("Reminder title must contain 1 to 200 characters")
        title = redact(title, (self.settings.llm_api_key, self.settings.search_api_key))
        identifier = str(uuid.uuid4())
        with self.store.connection() as db:
            db.execute("""
                INSERT INTO p1_automation_reminders(id, topic_id, title, due_at, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (identifier, topic_id, title, self._utc(payload["due_at"]), self.clock().isoformat()))
            row = db.execute("SELECT * FROM p1_automation_reminders WHERE id=?", (identifier,)).fetchone()
        return self._reminder(row)

    def list_reminders(self, topic_id):
        self.store.get_topic(topic_id)
        with self.store.connection() as db:
            rows = db.execute("""
                SELECT * FROM p1_automation_reminders WHERE topic_id=? ORDER BY due_at, id
            """, (topic_id,)).fetchall()
        return [self._reminder(row) for row in rows]

    def acknowledge(self, topic_id, reminder_id):
        self.store.get_topic(topic_id)
        with self.store.connection() as db:
            updated = db.execute("""
                UPDATE p1_automation_reminders SET acknowledged_at=COALESCE(acknowledged_at, ?)
                WHERE topic_id=? AND id=?
            """, (self.clock().isoformat(), topic_id, reminder_id)).rowcount
            if not updated:
                raise KeyError(reminder_id)
            row = db.execute("SELECT * FROM p1_automation_reminders WHERE topic_id=? AND id=?",
                             (topic_id, reminder_id)).fetchone()
        return self._reminder(row)

    def _error_type(self, exc):
        return redact(type(exc).__name__, (self.settings.llm_api_key, self.settings.search_api_key))[:80]

    def _runtime_ready(self):
        worker = self.runtime._worker
        return worker is not None and not worker.done() and not self.runtime._closing

    async def start(self):
        if self._closed:
            raise RuntimeError("Automation is closed")
        if self._worker is None:
            self._worker = asyncio.create_task(self._loop())

    async def _loop(self):
        while not self._closed:
            await self.tick()
            if not self._closed:
                await asyncio.sleep(self.POLL_SECONDS)

    async def close(self):
        self._closed = True
        tasks = self._ticks | ({self._worker} if self._worker else set())
        tasks.discard(asyncio.current_task())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._worker = None

    async def tick(self):
        if self._closed or self._tick_lock.locked() or not self._runtime_ready():
            return
        task = asyncio.current_task()
        self._ticks.add(task)
        try:
            await self._tick()
        finally:
            self._ticks.discard(task)

    async def _tick(self):
        async with self._tick_lock:
            if self._closed or not self._runtime_ready():
                return
            now = self.clock()
            with self.store.connection() as db:
                rows = db.execute("""
                    SELECT * FROM p1_automation_schedules
                    WHERE enabled=1 AND next_run_at<=? ORDER BY next_run_at, topic_id LIMIT 1
                """, (now.isoformat(),)).fetchall()
            for row in rows:
                if self._closed or not self._runtime_ready():
                    return
                # Commit the key before calling Runtime: replay after any interruption
                # uses the runs table's UNIQUE(topic_id, idempotency_key) constraint.
                with self.store.connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    current = db.execute(
                        "SELECT * FROM p1_automation_schedules WHERE topic_id=?", (row["topic_id"],)
                    ).fetchone()
                    if not current["enabled"] or current["next_run_at"] > now.isoformat():
                        continue
                    key = current["pending_key"] or "p1-automation:" + str(uuid.uuid4())
                    existing = db.execute(
                        "SELECT id FROM runs WHERE topic_id=? AND idempotency_key=?", (row["topic_id"], key)
                    ).fetchone()
                    active = db.execute("""
                        SELECT id FROM runs WHERE topic_id=?
                        AND status IN ('queued','running','stopping','interrupted') LIMIT 1
                    """, (row["topic_id"],)).fetchone()
                    if active and not existing:
                        next_run = (now + timedelta(minutes=current["interval_minutes"])).isoformat()
                        db.execute("""
                            UPDATE p1_automation_schedules SET next_run_at=?, pending_key=NULL,
                            last_error=NULL WHERE topic_id=?
                        """, (next_run, row["topic_id"]))
                        continue
                    db.execute("UPDATE p1_automation_schedules SET pending_key=? WHERE topic_id=?",
                               (key, row["topic_id"]))
                try:
                    run = await self.runtime.enqueue(row["topic_id"], idempotency_key=key)
                except Exception as exc:  # noqa: BLE001 - isolate failures; preserve the replay key
                    if not self._closed and self._runtime_ready():
                        retry_at = (now + timedelta(seconds=self.POLL_SECONDS)).isoformat()
                        with self.store.connection() as db:
                            db.execute("""
                                UPDATE p1_automation_schedules SET next_run_at=?, last_error=?
                                WHERE topic_id=? AND revision=? AND pending_key=?
                            """, (retry_at, self._error_type(exc), row["topic_id"], current["revision"], key))
                    continue
                if self._closed or not self._runtime_ready():
                    return
                next_run = (now + timedelta(minutes=current["interval_minutes"])).isoformat()
                with self.store.connection() as db:
                    finished = db.execute("""
                        UPDATE p1_automation_schedules
                        SET next_run_at=?, last_run_id=?, last_error=NULL, pending_key=NULL
                        WHERE topic_id=? AND pending_key=? AND revision=?
                    """, (next_run, run["id"], row["topic_id"], key, current["revision"])).rowcount
                if finished and current["check_links"] and self.check_links:
                    try:
                        async with asyncio.timeout(self.LINK_TIMEOUT_SECONDS):
                            await self.check_links(row["topic_id"])
                    except Exception as exc:  # noqa: BLE001 - callbacks must not stop scheduling
                        if self._closed or not self._runtime_ready():
                            return
                        with self.store.connection() as db:
                            db.execute("""
                                UPDATE p1_automation_schedules SET last_error=?
                                WHERE topic_id=? AND revision=? AND last_run_id=?
                            """, (self._error_type(exc), row["topic_id"], current["revision"], run["id"]))
