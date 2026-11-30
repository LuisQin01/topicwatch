"""Offline import contracts exercised against the production Store and Runtime."""

import json

import pytest

from topicwatch.config import Settings
from topicwatch.store import Store

TEXT = (
    "TopicWatch keeps source paragraphs and checks every quoted claim before archival.\n"
    "An embedded link https://example.org/original does not change the uploaded source identity.\n"
)


def setup_imports(tmp_path, **settings_kwargs):
    from topicwatch.imports import ImportService

    store = Store(tmp_path)
    settings = Settings(data_dir=tmp_path, **settings_kwargs)
    topic = store.create_topic({
        "title": "研究资料", "description": "研究资料来源与证据校验方法", "allowed_domains": ["example.org"],
    })
    return store, settings, topic, ImportService(store, settings)


def test_markdown_prepare_persists_preview_without_archival(tmp_path):
    from topicwatch.imports import ImportService

    store, settings, topic, service = setup_imports(tmp_path)
    preview = service.prepare(topic["id"], "notes.md", TEXT.encode(), "markdown")
    assert preview["kind"] == "markdown"
    assert preview["filename"] == "notes.md"
    assert preview["id"]
    assert preview["run_id"] is None
    assert preview["diagnostics"] == []
    candidate, = preview["candidates"]
    assert candidate["read_status"] == "read"
    document = candidate["document"]
    assert document["url"].startswith(f"https://imports.topicwatch.invalid/{topic['id']}/")
    assert document["final_url"] == document["url"] == candidate["url"]
    assert document["metadata"]["user_uploaded"] is True
    assert document["metadata"]["original_filename"] == "notes.md"
    assert document["paragraphs"][0] == {"id": "p001", "text": TEXT.splitlines()[0]}
    assert preview["paragraphs"] == document["paragraphs"]
    assert ImportService(Store(tmp_path), settings).get(topic["id"], preview["id"]) == preview
    assert store.list_runs() == []
    assert store.list_documents(topic["id"]) == []
    again = service.prepare(topic["id"], "notes.md", (TEXT + "Updated content").encode(), "markdown")
    assert again["candidates"][0]["url"] == candidate["url"]


@pytest.mark.parametrize("content", [
    (b'{"items":[{"url":"https://example.org/a?utm_source=demo","title":"A"},'
     b'{"url":"https://example.org/a#part"},{"url":"https://example.org/b"}]}'),
    (b'- [A](https://example.org/a?utm_source=demo)\nhttps://example.org/a#part\n'
     b'1. https://example.org/b\n'),
])
def test_reading_list_preview_deduplicates_without_reading(tmp_path, content):
    store, _, topic, service = setup_imports(tmp_path)
    preview = service.prepare(topic["id"], "reading.txt", content, "reading_list")
    assert [c["url"] for c in preview["candidates"]] == [
        "https://example.org/a", "https://example.org/b"]
    assert preview["candidates"][0]["title"] == "A"
    assert all(c["document"] is None and c["read_status"] == "pending" for c in preview["candidates"])
    assert preview["paragraphs"] == []
    assert preview["diagnostics"][0]["code"] == "duplicate_url"
    assert store.list_runs() == []


@pytest.mark.parametrize("content", [
    b'https://example.org/good\nhttps://user:secret@example.org/private',
    b'https://127.0.0.1/private', b'http://[::1]/', b'http://localhost/private',
    b'https://other.example/article', b'https://imports.topicwatch.invalid/a',
    b'{"items":[{"url":"https://example.org/a"},{}]}',
    b'{"items":[{"url":"https://example.org/a","title":123}]}',
    b'{"items":[{"url":"https://example.org/a"}],"ignored":"secret"}',
    b'{"items":', b'["https://example.org/a"]',
    b'https://example.org/a\nnot-a-url secret', b'- [broken](https://example.org/a',
    b'', b'\xff',
])
def test_invalid_reading_list_is_rejected_whole_without_leaking_input(tmp_path, content):
    store, _, topic, service = setup_imports(tmp_path)
    with pytest.raises(ValueError) as exc:
        service.prepare(topic["id"], "reading.txt", content, "reading_list")
    assert "secret" not in str(exc.value)
    assert store.list_runs() == []
    with store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM p1_imports_prepared").fetchone()[0] == 0


@pytest.mark.parametrize("budget,count", [(2, 3), (30, 21)])
def test_candidate_limit_rejects_instead_of_truncating(tmp_path, budget, count):
    store, _, topic, service = setup_imports(tmp_path, max_candidates=budget)
    content = json.dumps({"items": [{"url": f"https://example.org/{i}"} for i in range(count)]}).encode()
    with pytest.raises(ValueError, match="候选数量"):
        service.prepare(topic["id"], "reading.json", content, "reading_list")
    assert store.list_runs() == []


@pytest.mark.parametrize("filename,content,kind", [
    ("../private.md", TEXT.encode(), "markdown"),
    ("/etc/passwd", TEXT.encode(), "markdown"),
    ("C:\\private.md", TEXT.encode(), "markdown"),
    ("bad\x00.md", TEXT.encode(), "markdown"),
    ("", TEXT.encode(), "markdown"),
    ("notes.md", TEXT.encode(), "html"),
    ("notes.md", b"x" * (10 * 1024 * 1024 + 1), "markdown"),
    ("notes.md", "/etc/passwd", "markdown"),
])
def test_upload_contract_rejects_paths_unsupported_kinds_and_large_files(tmp_path, filename, content, kind):
    store, _, topic, service = setup_imports(tmp_path)
    with pytest.raises(ValueError):
        service.prepare(topic["id"], filename, content, kind)
    with store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM p1_imports_prepared").fetchone()[0] == 0


def test_pdf_extracts_page_evidence_and_rejects_unreadable_or_overlimit_pdf(tmp_path):
    from test_providers_reader import text_pdf

    store, _, topic, service = setup_imports(tmp_path)
    preview = service.prepare(topic["id"], "paper.pdf", text_pdf(2), "pdf")
    document = preview["candidates"][0]["document"]
    assert [p["page"] for p in preview["paragraphs"]] == [1, 2]
    assert document["metadata"]["page_count"] == 2
    assert document["metadata"]["user_uploaded"] is True
    for content in (text_pdf(41), text_pdf(text=""), b"%PDF-malformed secret", TEXT.encode()):
        with pytest.raises(ValueError) as exc:
            service.prepare(topic["id"], "paper.pdf", content, "pdf")
        assert "secret" not in str(exc.value)
    assert store.list_documents(topic["id"]) == []


class ImportProvider:
    """Synthetic decisions/reviews; no external API and no model-quality claims."""

    def __init__(self, verdict="supported", bad_quote=False):
        self.verdict = verdict
        self.bad_quote = bad_quote
        self.contexts = []
        self.reads = []
        self.reviews = []

    async def action(self, context):
        self.contexts.append(context)
        for candidate in context["candidates"]:
            if candidate["outcome"]:
                continue
            if candidate["read_status"] == "pending":
                return {"tool": "read_source", "arguments": {"candidate_id": candidate["id"]}}
            paragraph = candidate["document"]["paragraphs"][0]
            evidence = {"id": "e1", "paragraph_id": paragraph["id"],
                        "quote": "invented quote" if self.bad_quote else paragraph["text"]}
            if "page" in paragraph:
                evidence["page"] = paragraph["page"]
            note = {
                "decision": "include", "reason": "Synthetic import test", "title": "Imported source",
                "summary": [{"text": paragraph["text"], "evidence_ids": ["e1"]}],
                "key_points": [{"text": paragraph["text"], "evidence_ids": ["e1"]}],
                "evidence": [evidence], "limitations": [], "tags": [],
            }
            return {"tool": "propose_note", "arguments": {
                "candidate_id": candidate["id"], "decision": "include", "reason": "Synthetic test", "note": note,
            }}
        return {"tool": "finish_run", "arguments": {"reason": "Synthetic import test finished"}}

    async def review_note(self, note):
        self.reviews.append(note)
        return {
            "model": "synthetic-import-reviewer",
            "claims": [{"claim_id": f"{section}:{i}", "verdict": self.verdict, "reason": "Synthetic review"}
                       for section in ("summary", "key_points") for i, _ in enumerate(note[section])],
            "limitations_consistent": True, "limitations_reason": "Synthetic consistency check",
        }

    async def read(self, url):
        from topicwatch.reader.extract import extract_document

        assert not url.startswith("https://imports.topicwatch.invalid/")
        self.reads.append(url)
        return extract_document(TEXT.encode(), "text/markdown", url)

    async def search(self, *args):
        raise AssertionError("Import runs must not search")

    async def aclose(self):
        pass


@pytest.mark.parametrize("verdict,bad_quote,archived", [
    ("supported", False, True), ("unsupported", False, False), ("supported", True, False),
])
async def test_uploaded_source_uses_real_runtime_validation_and_review(tmp_path, verdict, bad_quote, archived):
    from topicwatch.imports import ImportService
    from topicwatch.runtime import Runtime

    store, settings, topic, service = setup_imports(tmp_path)
    prepared = service.prepare(topic["id"], "notes.md", TEXT.encode(), "markdown")
    service = ImportService(Store(tmp_path), settings)
    provider = ImportProvider(verdict, bad_quote)
    runtime = Runtime(store, settings, provider)
    await runtime.start()
    try:
        queued = await service.submit(topic["id"], prepared["id"], runtime)
        assert queued["input_mode"] == "import"
        assert queued["import_id"] == prepared["id"]
        assert queued["config_snapshot"]["allowed_domains"] == ["example.org"]
        assert len(store.list_candidates(queued["id"])) == 1
        finished = await runtime.wait(queued["id"])
        assert finished["counters"]["new"] == int(archived)
        assert finished["counters"]["needs_review"] == int(not archived)
        assert bool(store.list_documents(topic["id"])) is archived
        assert len(provider.reviews) == (0 if bad_quote else 1)
        assert provider.reads == []
        assert provider.contexts[0]["candidates"][0]["document"] == prepared["candidates"][0]["document"]
        assert finished["budget"]["search_calls"] == finished["budget"]["read_calls"] == 0
        assert (await service.submit(topic["id"], prepared["id"], runtime))["id"] == queued["id"]
        assert len(store.list_runs()) == 1
        assert service.get(topic["id"], prepared["id"])["run_id"] == queued["id"]
        saved = Store(tmp_path).get_results(queued["id"])["items"][0]
        assert saved["note_reviews"][-1]["review"]["stage"] == ("structural" if bad_quote else "semantic")
    finally:
        await runtime.close()


async def test_reading_list_is_fully_seeded_before_worker_runs(tmp_path):
    from topicwatch.runtime import Runtime

    store, settings, topic, service = setup_imports(tmp_path)
    prepared = service.prepare(topic["id"], "reading.txt", b'https://example.org/a\nhttps://example.org/b',
                               "reading_list")
    provider = ImportProvider()
    runtime = Runtime(store, settings, provider)
    await runtime.start()
    try:
        queued = await service.submit(topic["id"], prepared["id"], runtime)
        assert all(c["read_status"] == "pending" for c in store.list_candidates(queued["id"]))
        run = await runtime.wait(queued["id"])
        assert len(provider.contexts[0]["candidates"]) == 2
        assert provider.reads == ["https://example.org/a", "https://example.org/b"]
        assert run["budget"]["search_calls"] == 0
        assert run["budget"]["read_calls"] == 2
        assert run["counters"]["pending"] == 0
    finally:
        await runtime.close()


@pytest.mark.parametrize("change", ["budget", "domains", "stopped", "store", "active"])
async def test_submit_rejects_invalid_runtime_or_changed_scope_without_partial_run(tmp_path, change):
    from topicwatch.runtime import Runtime

    store, settings, topic, service = setup_imports(tmp_path)
    prepared = service.prepare(topic["id"], "reading.txt", b'https://example.org/a\nhttps://example.org/b',
                               "reading_list")
    runtime = Runtime(store, settings, ImportProvider())
    if change == "budget":
        runtime.settings = Settings(data_dir=tmp_path, max_candidates=1)
    if change == "domains":
        store.update_topic(topic["id"], {"allowed_domains": ["other.example"]})
    if change == "store":
        runtime = Runtime(Store(tmp_path / "other"), settings, ImportProvider())
    if change != "stopped":
        await runtime.start()
    if change == "active":
        store.create_run(topic["id"], "live")
    before = store.list_runs()
    try:
        with pytest.raises((ValueError, RuntimeError)):
            await service.submit(topic["id"], prepared["id"], runtime)
        assert store.list_runs() == before
        assert service.get(topic["id"], prepared["id"])["run_id"] is None
    finally:
        await runtime.close()


async def test_seed_failure_rolls_back_run_and_all_candidates(tmp_path, monkeypatch):
    from topicwatch.runtime import Runtime

    store, settings, topic, service = setup_imports(tmp_path)
    prepared = service.prepare(topic["id"], "reading.txt", b'https://example.org/a\nhttps://example.org/b',
                               "reading_list")
    original = Store.add_candidate
    calls = []

    def fail_second(self, *args):
        # Other connections never observe a queued half-import.
        assert store.list_runs() == []
        calls.append(args)
        if len(calls) == 2:
            raise RuntimeError("Synthetic disk failure")
        return original(self, *args)

    runtime = Runtime(store, settings, ImportProvider())
    await runtime.start()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Store, "add_candidate", fail_second)
            with pytest.raises(RuntimeError, match="Synthetic disk failure"):
                await service.submit(topic["id"], prepared["id"], runtime)
        assert store.list_runs() == []
        assert service.get(topic["id"], prepared["id"])["run_id"] is None
        with store.connection() as db:
            assert db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == 0
        queued = await service.submit(topic["id"], prepared["id"], runtime)
        assert (await runtime.wait(queued["id"]))["counters"]["pending"] == 0
    finally:
        await runtime.close()


def test_public_preview_and_recent_imports_are_redacted_scoped_and_bounded(tmp_path):
    from topicwatch.imports import ImportService

    store, settings, topic, service = setup_imports(tmp_path, llm_api_key="test-llm-secret",
                                                  search_api_key="test-search-secret")
    content = (TEXT + " test-llm-secret test-search-secret").encode()
    preview = service.prepare(topic["id"], "test-llm-secret.md", content, "markdown")
    assert "test-llm-secret" not in json.dumps(preview)
    assert "test-search-secret" not in json.dumps(preview)
    fresh = ImportService(Store(tmp_path), settings)
    assert fresh.get_import(topic["id"], preview["id"]) == preview
    for index in range(21):
        latest = service.prepare(topic["id"], f"{index}.md", content, "markdown")
    recent = fresh.list_imports(topic["id"])
    assert len(recent) == 20
    assert recent[0]["id"] == latest["id"]
    assert all("paragraphs" not in row and "candidates" not in row for row in recent)
    assert all(row["candidate_count"] == 1 for row in recent)
    assert "test-search-secret" not in json.dumps(recent)
    other = store.create_topic({"title": "其他主题", "description": "另一主题资料与证据校验"})
    assert fresh.list_imports(other["id"]) == []
    with pytest.raises(KeyError):
        fresh.get_import(other["id"], preview["id"])
    with pytest.raises(KeyError):
        fresh.list_imports("missing-topic")


async def test_unrelated_run_cannot_claim_an_import_idempotency_key(tmp_path):
    from topicwatch.runtime import Runtime

    store, settings, topic, service = setup_imports(tmp_path)
    prepared = service.prepare(topic["id"], "notes.md", TEXT.encode(), "markdown")
    existing = store.create_run(topic["id"], "live", f"p1_import:{prepared['id']}")
    runtime = Runtime(store, settings, ImportProvider())
    await runtime.start()
    try:
        with pytest.raises(RuntimeError, match="幂等"):
            await service.submit(topic["id"], prepared["id"], runtime)
        assert store.get_run(existing["id"]) == existing
        assert store.list_candidates(existing["id"]) == []
        assert service.get_import(topic["id"], prepared["id"])["run_id"] is None
    finally:
        await runtime.close()


@pytest.mark.parametrize("content", [
    b'{"items":[{"url":"https://example.org/a","url":"https://example.org/b"}]}',
    b'{"items":[{"url":"https://example.org/a"}],"items":[{"url":"https://example.org/b"}]}',
])
def test_duplicate_json_fields_do_not_silently_discard_sources(tmp_path, content):
    _, _, topic, service = setup_imports(tmp_path)
    with pytest.raises(ValueError, match="JSON"):
        service.prepare(topic["id"], "list.json", content, "reading_list")


async def test_concurrent_resubmit_is_one_run_and_survives_queued_restart(tmp_path):
    import asyncio

    from topicwatch.imports import ImportService
    from topicwatch.runtime import Runtime

    store, settings, topic, service = setup_imports(tmp_path)
    prepared = service.prepare(topic["id"], "notes.md", TEXT.encode(), "markdown")
    runtime = Runtime(store, settings, ImportProvider())
    await runtime.start()
    queued = await service.submit(topic["id"], prepared["id"], runtime)
    await runtime.close()
    assert store.get_run(queued["id"])["status"] == "queued"
    restarted_store = Store(tmp_path)
    service = ImportService(restarted_store, settings)
    provider = ImportProvider()
    runtime = Runtime(restarted_store, settings, provider)
    await runtime.start()
    try:
        submitted = await asyncio.gather(*(service.submit(topic["id"], prepared["id"], runtime)
                                           for _ in range(3)))
        assert {run["id"] for run in submitted} == {queued["id"]}
        finished = await runtime.wait(queued["id"])
        assert finished["counters"]["new"] == 1
        assert len(restarted_store.list_runs()) == len(provider.reviews) == 1
        assert len(restarted_store.list_candidates(queued["id"])) == 1
    finally:
        await runtime.close()


async def test_pdf_page_evidence_reaches_production_archive(tmp_path):
    from test_providers_reader import text_pdf

    from topicwatch.runtime import Runtime

    store, settings, topic, service = setup_imports(tmp_path)
    prepared = service.prepare(topic["id"], "paper.pdf", text_pdf(2), "pdf")
    provider = ImportProvider()
    runtime = Runtime(store, settings, provider)
    await runtime.start()
    try:
        queued = await service.submit(topic["id"], prepared["id"], runtime)
        run = await runtime.wait(queued["id"])
        assert run["counters"]["new"] == 1
        assert provider.reviews[0]["evidence"][0]["page"] == 1
        assert provider.reads == []
        document, = store.list_documents(topic["id"])
        assert document["note"]["evidence"][0]["page"] == 1
    finally:
        await runtime.close()


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://10.0.0.1/", "http://192.168.1.2/", "http://169.254.169.254/",
    "http://[::ffff:127.0.0.1]/", "http://localhost/", "http://host.internal/",
    "https://imports.topicwatch.invalid/a", "https://user:secret@example.org/a",
])
def test_private_and_reserved_urls_are_rejected_even_without_domain_filter(tmp_path, url):
    _, _, topic, service = setup_imports(tmp_path)
    service.store.update_topic(topic["id"], {"allowed_domains": []})
    with pytest.raises(ValueError):
        service.prepare(topic["id"], "list.txt", url.encode(), "reading_list")
