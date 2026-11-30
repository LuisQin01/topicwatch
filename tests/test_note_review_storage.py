"""Real SQLite and HTTP rendering tests; all review text is synthetic."""

import json
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from lxml import html

from topicwatch.app import create_app
from topicwatch.store import Store


@pytest.fixture
def saved_candidate(tmp_path):
    store = Store(tmp_path)
    topic = store.create_topic({"title": "笔记审查", "description": "用于审查历史持久性测试的合成主题"})
    run = store.create_run(topic["id"], "fixture")
    url = "https://example.org/review"
    store.add_candidate(run["id"], {"url": url, "title": "合成来源"}, "review", url)
    candidate = store.list_candidates(run["id"])[0]
    return store, run, candidate


def test_review_history_preserves_drafts_across_reopen(saved_candidate, tmp_path):
    store, run, candidate = saved_candidate
    draft = {"title": "第一版草稿", "summary": [{"text": "未经确认的合成结论"}]}
    original = deepcopy(draft)
    queued = {"stage": "queued", "status": "pending", "diagnostics": []}
    store.save_note_review(run["id"], candidate["id"], draft, queued)
    draft["summary"][0]["text"] = "修改后的草稿"
    queued["diagnostics"].append("调用方后续修改")
    reopened = Store(tmp_path)
    failed = {"stage": "semantic", "status": "failed", "claims": [
        {"text": "修改后的草稿", "reason": "缺少支持证据"}
    ]}
    reopened.save_note_review(run["id"], candidate["id"], draft, failed)
    reopened.save_note_review(run["id"], candidate["id"], None, {
        "stage": "unavailable", "status": "failed", "diagnostics": ["审查服务不可用"]
    })
    persisted = Store(tmp_path).candidate(run["id"], candidate["id"])
    history = persisted["note_reviews"]
    assert len(history) == 3
    assert history[0]["draft"] == original
    assert history[0]["review"] == {"stage": "queued", "status": "pending", "diagnostics": []}
    assert history[1]["draft"] == draft and history[1]["review"] == failed
    assert history[2]["draft"] is None
    assert all(datetime.fromisoformat(entry["created_at"]).tzinfo for entry in history)
    assert persisted["outcome"] is None
    assert store.list_documents(run["topic_id"]) == []


@pytest.mark.parametrize("outcome", [None, "new", "updated", "duplicate", "excluded", "failed", "needs_review"])
def test_results_and_export_include_complete_review_history(saved_candidate, tmp_path, outcome):
    store, run, candidate = saved_candidate
    for stage, status in [("queued", "pending"), ("structural", "passed"), ("semantic", "failed")]:
        store.save_note_review(run["id"], candidate["id"], {"title": "保留的草稿"}, {
            "stage": stage, "status": status, "diagnostics": ["合成审查原因"]
        })
    other_url = "https://example.org/untouched"
    store.add_candidate(run["id"], {"url": other_url}, "review", other_url)
    untouched = store.list_candidates(run["id"])[1]
    if outcome:
        for entry in (candidate, untouched):
            store.record_outcome(run["id"], entry["id"], outcome, "合成结果")
    reopened = Store(tmp_path)
    result = reopened.get_results(run["id"])
    group = "items" if outcome else "pending"
    expected = reopened.candidate(run["id"], candidate["id"])["note_reviews"]
    assert result[group][0]["note_reviews"] == expected
    assert result[group][1]["note_reviews"] == []
    reopened.export_run(run["id"])
    exported = json.loads((tmp_path / "runs" / run["id"] / "results.json").read_text())
    assert exported[group][0]["note_reviews"] == expected
    assert exported[group][1]["note_reviews"] == []


@pytest.mark.parametrize("invalid", ["other_run", "missing_run", "missing_candidate"])
def test_review_rejects_wrong_candidate_ownership_without_writes(saved_candidate, invalid):
    store, run, candidate = saved_candidate
    other_topic = store.create_topic({"title": "其他主题", "description": "用于验证跨运行候选归属的主题"})
    other_run = store.create_run(other_topic["id"], "fixture")
    run_id = other_run["id"] if invalid == "other_run" else run["id"]
    if invalid == "missing_run":
        run_id = "missing"
    candidate_id = "missing" if invalid == "missing_candidate" else candidate["id"]
    with pytest.raises(ValueError, match="does not belong"):
        store.save_note_review(run_id, candidate_id, {"title": "不能保存"}, {
            "stage": "queued", "status": "pending", "diagnostics": []
        })
    assert store.candidate(run["id"], candidate["id"]) == candidate
    assert store.list_candidates(other_run["id"]) == []


@pytest.mark.parametrize("outcome", [None, "needs_review", "excluded", "new"])
def test_run_page_shows_escaped_expandable_review_history(saved_candidate, tmp_path, outcome):
    store, run, candidate = saved_candidate
    attack = '<img src=x onerror="alert(1)"><script>alert(2)</script>'
    store.update_candidate(run["id"], candidate["id"], title=attack, url="javascript:alert(3)")
    store.save_note_review(run["id"], candidate["id"], {"title": attack, "summary": [
        {"text": "待核对的中文结论 " + attack, "evidence_ids": ["e1"]}
    ]}, {"stage": "queued", "status": "pending", "diagnostics": []})
    store.save_note_review(run["id"], candidate["id"], None, {
        "stage": "semantic", "status": "failed", "diagnostics": ["证据不足 " + attack],
        "claims": [{"reason": "论断超出证据范围 " + attack}]
    })
    if outcome:
        store.record_outcome(run["id"], candidate["id"], outcome, "需要人工核对 " + attack)
    settings = SimpleNamespace(mode="fixture", data_dir=tmp_path, host="127.0.0.1", port=8765)
    # No lifespan or worker: render the real Store through the production HTTP route.
    client = TestClient(create_app(settings=settings, store=store, runtime=object()),
                        base_url="http://127.0.0.1:8765")
    response = client.get(f'/runs/{run["id"]}')
    assert response.status_code == 200
    page = html.fromstring(response.text)
    sections = page.xpath('//*[@id="note-reviews"]')
    assert len(sections) == 1
    section = sections[0]
    text = section.text_content()
    assert "笔记审查记录" in text
    assert "待确认草稿" in text if outcome in (None, "needs_review") else "笔记草稿" in text
    assert "待核对的中文结论" in text and "证据不足" in text and "论断超出证据范围" in text
    assert "语义审查" in text and "未通过" in text and "等待审查" in text
    assert "未生成草稿" in text and "刷新" in text
    assert attack in text  # It must remain visible as text, never executable markup.
    assert attack not in response.text
    assert not section.xpath('.//script | .//img | .//button | .//form')
    assert not section.xpath('.//*[@onerror or @onload] | .//a[starts-with(@href,"javascript:")]')
    assert len(section.xpath('.//details')) >= 2
    for entry in store.candidate(run["id"], candidate["id"])["note_reviews"]:
        assert entry["created_at"] in text
    assert store.list_documents(run["topic_id"]) == []
    assert client.get(f'/api/runs/{run["id"]}/results').json()["items" if outcome else "pending"][0]["note_reviews"]
    client.close()
