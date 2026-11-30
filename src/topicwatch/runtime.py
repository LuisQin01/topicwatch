"""Sequential, persisted research runner. Providers never get filesystem tools."""

import asyncio
import fcntl
import time
from contextlib import suppress

from .config import ConfigurationError
from .providers.live import ProviderError, TransientProviderError
from .providers.protocol import library_entries, redact
from .reader import TransientReaderError
from .reader.extract import ReaderError
from .store import now

TERMINAL = {"completed", "completed_with_warnings", "failed", "cancelled", "interrupted"}


class BudgetExceeded(Exception):
    pass


class Runtime:
    def __init__(self, store, settings, provider=None):
        self.store = store
        self.settings = settings
        self.provider = provider
        self._provider_injected = provider is not None
        self._worker = None
        self._active_task = None
        self._active_id = None
        self._wake = asyncio.Event()
        self._closing = False
        self._lock = None

    async def start(self):
        if self._worker is not None:
            return
        # Held for the runtime lifetime; nonblocking flock, closed by _release_lock.
        lock = open(self.store.data_dir / ".runtime.lock", "a+")  # noqa: ASYNC230, SIM115
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lock.close()
            raise RuntimeError("Another runner holds the runtime lock") from exc
        self._lock = lock
        try:
            # Persisted cancellation wins over pending archive recovery.
            for run in self.store.list_runs():
                self._finish_cancel(run["id"])
            self.store.recover_intents()
            for run in self.store.list_runs():
                if run["status"] == "queued" and self._mode_mismatch(run):
                    continue
                if run["status"] == "running":
                    self.store.update_run(
                        run["id"], status="interrupted", stop_reason="Process interrupted", ended_at=now()
                    )
                    self.store.event(run["id"], "run_interrupted")
                    self.store.export_run(run["id"])
            self._closing = False
            self._worker = asyncio.create_task(self._supervise())
            self._wake.set()
        except BaseException:
            self._release_lock()
            raise

    def _release_lock(self):
        if self._lock:
            fcntl.flock(self._lock, fcntl.LOCK_UN)
            self._lock.close()
            self._lock = None

    async def close(self):
        self._closing = True
        try:
            if self._worker:
                self._worker.cancel()
                with suppress(asyncio.CancelledError):
                    await self._worker
                self._worker = None
            if self.provider:
                await self.provider.aclose()
        finally:
            self._release_lock()

    async def enqueue(self, topic_id, idempotency_key=None):
        if self._worker is None:
            raise RuntimeError("Runtime is not started")
        run = self.store.create_run(topic_id, self.settings.mode, idempotency_key)
        if "limits" not in run["budget"]:
            budget = {**run["budget"], "limits": self.settings.budget_limits()}
            run = self.store.update_run(run["id"], budget=budget)
        self._wake.set()
        return run

    async def cancel(self, run_id):
        run = self.store.get_run(run_id)
        if run["status"] in TERMINAL and run["status"] != "interrupted":
            return run
        self.store.event(run_id, "cancel_requested")
        self.store.update_run(run_id, status="stopping", stop_reason="User cancelled")
        if self._active_id == run_id and self._active_task:
            self._active_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._active_task
        self._finish_cancel(run_id)
        return self.store.get_run(run_id)

    def _finish_cancel(self, run_id):
        status = self.store.get_run(run_id)["status"]
        if status not in {"queued", "running", "interrupted", "stopping"}:
            return status == "cancelled"
        if not self.store.cancel_requested(run_id):
            return False
        self.store.update_run(run_id, status="cancelled", stop_reason="User cancelled", ended_at=now())
        self.store.event(run_id, "run_finished", {"status": "cancelled"})
        self.store.export_run(run_id)
        return True

    async def resume(self, run_id):
        if self._worker is None:
            raise RuntimeError("Runtime is not started")
        run = self.store.get_run(run_id)
        if run["status"] != "interrupted":
            raise RuntimeError("Only interrupted runs can resume")
        if run["mode"] != self.settings.mode:
            raise RuntimeError("Resume requires the original mode")
        self.store.recover_intents()
        run = self.store.update_run(run_id, status="queued", stop_reason=None, ended_at=None)
        self.store.event(run_id, "run_resumed")
        self._wake.set()
        return run

    async def wait(self, run_id):
        while True:
            run = self.store.get_run(run_id)
            if run["status"] in TERMINAL:
                return run
            if self._worker and self._worker.done():
                await self._worker
                raise RuntimeError("Runtime worker stopped")
            await asyncio.sleep(0.01)

    async def _supervise(self):
        while True:
            queued = [r for r in reversed(self.store.list_runs()) if r["status"] == "queued"]
            if not queued:
                self._wake.clear()
                await self._wake.wait()
                continue
            run_id = queued[0]["id"]
            self._active_id = run_id
            self._active_task = asyncio.create_task(self._execute(run_id))
            try:
                await self._active_task
            except asyncio.CancelledError:
                if self._closing:
                    raise
            finally:
                # A task cancelled before its coroutine enters has no finally block.
                self._finish_cancel(run_id)
                self._active_task = None
                self._active_id = None

    def _mode_mismatch(self, run):
        if run["mode"] == self.settings.mode:
            return False
        self.store.update_run(
            run["id"], status="interrupted", stop_reason="Runtime mode differs from original run mode",
            ended_at=now(),
        )
        self.store.event(run["id"], "run_interrupted", {"code": "mode_mismatch"})
        self.store.export_run(run["id"])
        return True

    async def _execute(self, run_id):
        if self._finish_cancel(run_id):
            return
        run = self.store.get_run(run_id)
        if self._mode_mismatch(run):
            return
        self._last_tick = time.monotonic()
        budget = run["budget"]
        budget.setdefault("limits", self.settings.budget_limits())
        self.store.update_run(
            run_id, status="running", budget=budget, started_at=run["started_at"] or now(), heartbeat_at=now()
        )
        self.store.event(run_id, "run_started", {"mode": run["mode"]})
        try:
            if not self._provider_injected:
                self.settings.validate_live(require_search=(
                    run.get("input_mode") != "import"
                    and run.get("search_source", {"provider": "tavily"})["provider"] == "tavily"
                ))
            if self.provider is None:
                from .providers import create_provider

                self.provider = create_provider(self.settings)
            self.store.update_run(
                run_id,
                provider=type(self.provider).__name__,
                model=self.settings.llm_model if run["mode"] == "live" else "synthetic-fixture",
            )
            remaining = budget["limits"]["max_seconds"] - budget["elapsed_seconds"]
            if remaining <= 0:
                raise BudgetExceeded("Elapsed time budget exhausted")
            async with asyncio.timeout(remaining):
                reason = await self._loop(run_id)
            self._assert_running(run_id)
            counters = self.store.get_run(run_id)["counters"]
            status = (
                "completed_with_warnings"
                if any(counters[k] for k in ("failed", "needs_review", "pending"))
                else "completed"
            )
            self.store.update_run(
                run_id, status=status, phase="finalizing", stop_reason=reason, ended_at=now()
            )
        except (BudgetExceeded, TimeoutError) as exc:
            reason = str(exc) if isinstance(exc, BudgetExceeded) else "Elapsed time budget exhausted"
            self.store.update_run(
                run_id,
                status="completed_with_warnings",
                phase="finalizing",
                stop_reason=reason,
                ended_at=now(),
            )
        except asyncio.CancelledError:
            cancelled = self.store.get_run(run_id)["status"] == "stopping"
            self.store.update_run(
                run_id,
                status="cancelled" if cancelled else "interrupted",
                stop_reason="User cancelled" if cancelled else "Runtime closed",
                ended_at=now(),
            )
            if not cancelled:
                self.store.event(run_id, "run_interrupted")
            raise
        except OSError:
            # The durable intent is replayed on restart/resume; never count a partial file write.
            self.store.update_run(
                run_id,
                status="interrupted",
                stop_reason="Archive I/O interrupted",
                last_error="ArchiveIOError",
                ended_at=now(),
            )
            self.store.event(run_id, "run_interrupted", {"code": "archive_io"})
        except Exception as exc:  # noqa: BLE001 -- isolate provider failures and redact raw diagnostics
            # Untrusted provider exception messages can contain keys or raw response bodies.
            diagnostic = self._diagnostic(exc)
            error = diagnostic["code"]
            if diagnostic["message"]:
                error += ": " + diagnostic["message"]
            self.store.update_run(
                run_id, status="failed", stop_reason=error, last_error=error, ended_at=now()
            )
            self.store.event(run_id, "run_failed", diagnostic)
        finally:
            self._checkpoint(run_id)
            self.store.event(run_id, "run_finished", {"status": self.store.get_run(run_id)["status"]})
            try:
                self.store.export_run(run_id)
            except OSError:
                status = self.store.get_run(run_id)["status"]
                self.store.update_run(
                    run_id,
                    status="cancelled" if status == "cancelled" else "interrupted",
                    last_error="ExportIOError",
                    stop_reason="Export I/O interrupted",
                )
                self.store.event(run_id, "export_failed", {"code": "export_io"})

    def _diagnostic(self, exc):
        message = ""
        if isinstance(exc, (ConfigurationError, ProviderError, ReaderError)):
            message = redact(str(exc), (self.settings.llm_api_key, self.settings.search_api_key))
            message = " ".join(message.split())[:500]
        return {"code": type(exc).__name__[:100], "message": message}

    def _assert_running(self, run_id):
        run = self.store.get_run(run_id)
        if self._closing or run["status"] != "running":
            raise asyncio.CancelledError
        # A transport can suppress cancellation or finish without yielding. Check
        # the durable clock too, before retrying or accepting any late result.
        budget = run["budget"]
        elapsed = budget["elapsed_seconds"] + max(0, time.monotonic() - self._last_tick)
        if elapsed >= budget["limits"]["max_seconds"]:
            raise BudgetExceeded("Elapsed time budget exhausted")

    def _checkpoint(self, run_id):
        budget = self.store.get_run(run_id)["budget"]
        tick = time.monotonic()
        budget["elapsed_seconds"] += max(0, tick - self._last_tick)
        self._last_tick = tick
        self.store.update_run(run_id, budget=budget, heartbeat_at=now())
        return budget

    async def _call(self, run_id, counter, method, *args):
        # Transport adapters make one attempt. Retries consume the same persisted
        # tool budgets as initial calls, including across interruption/resume.
        for attempt in range(3):
            try:
                return await self._attempt(run_id, counter, method, *args)
            except (TransientProviderError, TransientReaderError) as exc:
                self._assert_running(run_id)
                budget = self._checkpoint(run_id)
                if budget[counter] >= budget["limits"]["max_" + counter]:
                    raise BudgetExceeded(counter + " budget exhausted") from None
                if attempt == 2:
                    raise
                delay = max(0.25 * (2 ** attempt), exc.retry_after or 0)
                self.store.event(run_id, "call_retry", {
                    "call_id": f"{counter}-{budget[counter]}", "tool": counter,
                    "code": exc.code, "retry": attempt + 1, "delay_seconds": delay,
                })
                await asyncio.sleep(delay)

    async def _attempt(self, run_id, counter, method, *args):
        self._assert_running(run_id)
        budget = self._checkpoint(run_id)
        if budget[counter] >= budget["limits"]["max_" + counter]:
            raise BudgetExceeded(counter + " budget exhausted")
        budget[counter] += 1
        self.store.update_run(run_id, budget=budget)
        call_id = f"{counter}-{budget[counter]}"
        self.store.event(run_id, "call_started", {"call_id": call_id, "tool": counter})
        started = time.monotonic()
        succeeded = False
        try:
            result = await method(*args)
            succeeded = True
        finally:
            self._checkpoint(run_id)
            self.store.event(
                run_id,
                "call_finished",
                {
                    "call_id": call_id,
                    "tool": counter,
                    "duration_seconds": time.monotonic() - started,
                    "succeeded": succeeded,
                },
            )
            self._assert_running(run_id)
        return result

    def _progress(self, run_id):
        return (
            [(c["id"], c["read_status"], c["outcome"]) for c in self.store.list_candidates(run_id)],
            self.store.get_run(run_id).get("library_lookup"),
        )

    def _feedback(self, run_id, tool, code, message):
        result = redact({"tool": tool[:40], "code": code[:100], "message": message},
                        (self.settings.llm_api_key, self.settings.search_api_key))
        result["message"] = result["message"][:500]
        self.store.update_run(run_id, last_tool_result=result)

    def _save_note_review(self, run_id, candidate_id, draft, review):
        secrets = (self.settings.llm_api_key, self.settings.search_api_key)
        self.store.save_note_review(run_id, candidate_id, redact(draft, secrets), redact(review, secrets))

    async def _review_note(self, run_id, candidate_id, note):
        from .providers.review import validate_review

        self.store.update_run(run_id, phase="reviewing")
        self._save_note_review(run_id, candidate_id, note, {"stage": "semantic", "status": "pending"})
        self.store.event(run_id, "note_review_started", {"candidate_id": candidate_id})
        try:
            reviewer = getattr(self.provider, "review_note", None)
            if reviewer is None:
                raise ProviderError("Provider does not support semantic note review")
            result = await self._call(run_id, "model_calls", reviewer, note)
            # Recompute approval; neither a provider-supplied flag nor partial coverage is sufficient.
            review = validate_review(result, note)
        except (BudgetExceeded, asyncio.CancelledError) as exc:
            self._save_note_review(run_id, candidate_id, note, {
                "stage": "unavailable", "status": "pending",
                "diagnostics": [{"code": type(exc).__name__, "message": "Review interrupted; not approved"}],
            })
            raise
        except Exception as exc:  # noqa: BLE001 -- unavailable reviews must never approve archival
            review = {"passed": False, "stage": "unavailable", "status": "failed",
                      "diagnostics": [self._diagnostic(exc)]}
        else:
            review.update(stage="semantic", status="passed" if review["passed"] else "failed")
        self._save_note_review(run_id, candidate_id, note, review)
        self.store.event(run_id, "note_review_finished", {
            "candidate_id": candidate_id, "passed": review["passed"], "stage": review["stage"],
        })
        if not review["passed"]:
            reason = ("Semantic support review did not pass" if review["stage"] == "semantic"
                      else "Semantic support review unavailable; not approved")
            self.store.record_outcome(run_id, candidate_id, "needs_review", reason)
        return review["passed"]

    async def _loop(self, run_id):
        from .schemas import validate_action

        while True:
            self._assert_running(run_id)
            run = self.store.get_run(run_id)
            if run["budget"]["no_progress"] >= run["budget"]["limits"]["max_no_progress"]:
                raise BudgetExceeded("No progress within action budget")
            context = {
                "topic": run["config_snapshot"],
                "candidates": self.store.list_candidates(run_id),
                "library": (run["library_lookup"]["results"] if run.get("library_lookup") is not None
                            else self.store.list_documents(run["topic_id"])),
                "budget": run["budget"],
                "mode": run["mode"],
                "input_mode": run.get("input_mode", "research"),
                "library_lookup": run.get("library_lookup"),
                "last_tool_result": run.get("last_tool_result"),
            }
            before = self._progress(run_id)
            action = await self._call(run_id, "model_calls", self.provider.action, context)
            tool = ""
            try:
                tool, args = validate_action(action)
                if tool == "finish_run":
                    return args["reason"]
                if tool in {"read_source", "propose_note"} and not any(
                    c["id"] == args["candidate_id"] for c in context["candidates"]
                ):
                    self.store.event(run_id, "guardrail_blocked", {"code": "invalid_candidate"})
                    self._feedback(run_id, tool, "invalid_candidate", "Choose a candidate ID from this run")
                else:
                    result = await self._tool(run_id, tool, args)
                    self._feedback(run_id, tool, *(result or ("ok", "Action completed")))
            except (ConfigurationError, ProviderError, ReaderError):
                raise
            except ValueError:
                self.store.event(run_id, "guardrail_blocked", {"code": "invalid_action"})
                self._feedback(run_id, tool, "invalid_action", "Use an allowed tool and its exact argument schema")
            budget = self._checkpoint(run_id)
            budget["no_progress"] = budget["no_progress"] + 1 if before == self._progress(run_id) else 0
            self.store.update_run(run_id, budget=budget)

    async def _tool(self, run_id, tool, args):
        from .security.urls import validate_public_url

        run = self.store.get_run(run_id)
        allowed = run["config_snapshot"]["allowed_domains"]
        if tool == "search_sources":
            if run.get("input_mode") == "import":
                return "import_scope", "Process only the imported candidates; search is disabled for this run"
            self.store.update_run(run_id, phase="searching")
            self.store.event(run_id, "query_planned", {"query": args["query"]})
            remaining = run["budget"]["limits"]["max_candidates"] - len(self.store.list_candidates(run_id))
            if remaining <= 0:
                raise BudgetExceeded("Candidate budget exhausted")
            limit = min(args["limit"], remaining)
            source = run.get("search_source", {"provider": "tavily", "feed_urls": []})
            if run["mode"] == "live" and source["provider"] != "tavily":
                from functools import partial

                from .providers.sources import search_sources

                search = partial(search_sources, source, proxy_url=self.settings.proxy_url)
            else:
                search = self.provider.search
            hits = await self._call(run_id, "search_calls", search, args["query"], limit, allowed)
            hits = redact(hits, (self.settings.llm_api_key, self.settings.search_api_key))
            if not isinstance(hits, list):
                raise ValueError("Search result must be a list")
            accepted = 0
            blocked = False
            for hit in hits[:100]:
                if accepted >= limit:
                    break
                try:
                    canonical = validate_public_url(hit["url"], allowed)
                except (ValueError, KeyError, TypeError):
                    self.store.event(run_id, "guardrail_blocked", {"code": "unsafe_search_url"})
                    blocked = True
                    continue
                accepted += self.store.add_candidate(run_id, hit, args["query"], canonical)
            self.store.event(run_id, "search_finished", {"returned": len(hits), "accepted": accepted})
            if blocked:
                return "unsafe_search_url", f"Unsafe results rejected; accepted {accepted} candidates"
        elif tool == "read_source":
            candidate = self.store.candidate(run_id, args["candidate_id"])
            if candidate["outcome"] or candidate["read_status"] == "read":
                return
            self.store.update_run(run_id, phase="reading")
            self.store.event(run_id, "read_started", {"candidate_id": candidate["id"]})
            try:
                validate_public_url(candidate["url"], allowed)
                document = await self._call(run_id, "read_calls", self.provider.read, candidate["url"])
                validate_public_url(document["url"], allowed)
                validate_public_url(document["final_url"], allowed)
            except (BudgetExceeded, asyncio.CancelledError):
                raise
            except Exception as exc:  # noqa: BLE001 -- isolate provider failures and redact raw diagnostics
                diagnostic = self._diagnostic(exc)
                error = diagnostic["code"]
                self.store.update_candidate(run_id, candidate["id"], read_status="failed", error_code=error)
                reason = "Read failed: " + error
                if diagnostic["message"]:
                    reason += ": " + diagnostic["message"]
                self.store.record_outcome(run_id, candidate["id"], "failed", reason)
                self.store.event(run_id, "read_failed", {"candidate_id": candidate["id"], **diagnostic})
                return diagnostic["code"], diagnostic["message"] or "Source read failed"
            self.store.update_candidate(run_id, candidate["id"], document=document, read_status="read")
            self.store.event(run_id, "read_finished", {"candidate_id": candidate["id"]})
        elif tool == "propose_note":
            candidate = self.store.candidate(run_id, args["candidate_id"])
            if candidate["outcome"] and args["decision"] != "include":
                return "already_decided", "Candidate already decided; only eligible include revisions are accepted"
            if args["decision"] == "include":
                from .schemas import validate_note

                self._assert_running(run_id)
                self._checkpoint(run_id)
                code = self.store.begin_note_attempt(
                    run_id, candidate["id"], redact(args["note"],
                        (self.settings.llm_api_key, self.settings.search_api_key)),
                )
                if code == "revision_budget":
                    raise BudgetExceeded("Note revision budget exhausted")
                if code == "run_inactive":
                    raise asyncio.CancelledError
                if code != "accepted":
                    return code, ("Maximum three include attempts reached; keep candidate for manual review"
                                  if code == "revision_limit" else "Candidate is not eligible for revision")
                try:
                    note = validate_note(args["note"], candidate["document"])
                except ValueError as exc:
                    diagnostics = getattr(exc, "diagnostics", [{
                        "code": "invalid_note", "path": [], "message": "Invalid note structure or evidence",
                    }])
                    self._save_note_review(run_id, candidate["id"], args["note"], {
                        "stage": "structural", "status": "failed", "diagnostics": diagnostics,
                    })
                    self.store.record_outcome(
                        run_id, candidate["id"], "needs_review", "Note evidence validation failed"
                    )
                    self.store.event(
                        run_id,
                        "guardrail_blocked",
                        {"candidate_id": candidate["id"], "code": "invalid_evidence"},
                    )
                    return "invalid_evidence", "Note evidence validation failed; candidate needs review"
                from .revision import review_retention

                retention = review_retention(candidate, note)
                if retention["protected_count"]:
                    self._save_note_review(run_id, candidate["id"], note, retention)
                    if not retention["passed"]:
                        self.store.record_outcome(run_id, candidate["id"], "needs_review",
                                                  "Revision changed or removed supported claims")
                        self.store.event(run_id, "guardrail_blocked", {
                            "candidate_id": candidate["id"], "code": "retention_failed",
                            "missing_claim_ids": retention["missing_claim_ids"],
                        })
                        return "retention_failed", "Restore protected claims from the original semantic review"
                if run["mode"] == "live":
                    if not await self._review_note(run_id, candidate["id"], note):
                        return "semantic_review_failed", "Note not approved; inspect saved draft and review"
                else:
                    self._save_note_review(run_id, candidate["id"], note, {
                        "stage": "structural", "status": "passed", "semantic_review": "not_run_fixture",
                    })
                self._assert_running(run_id)
                self.store.update_run(run_id, phase="archiving")
                outcome = self.store.archive(run_id, candidate["id"], note)
            else:
                outcome = "excluded" if args["decision"] == "exclude" else "needs_review"
                if outcome == "needs_review":
                    self._save_note_review(run_id, candidate["id"], args["note"], {
                        "stage": "queued", "status": "pending", "diagnostics": [{
                            "code": "model_requested_review", "message": args["reason"],
                        }],
                    })
                self.store.record_outcome(run_id, candidate["id"], outcome, args["reason"])
            self.store.event(
                run_id, "candidate_decided", {"candidate_id": candidate["id"], "outcome": outcome}
            )
        elif tool == "lookup_library":
            query = redact(args.get("query", ""), (self.settings.llm_api_key, self.settings.search_api_key))[:2000]
            matches = self.store.list_documents(run["topic_id"], query)
            results, truncated = library_entries(matches, (self.settings.llm_api_key, self.settings.search_api_key))
            self.store.update_run(
                run_id, library_lookup={"query": query, "results": results, "truncated": truncated},
            )
        else:
            raise ValueError("Unknown tool")
