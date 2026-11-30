"""P1 library contracts. Synthetic archived input, no accuracy claims."""
import asyncio
import json

import pytest

from topicwatch.config import Settings
from topicwatch.store import Store


def archive(store, topic_id, url, body, title="资料", summary="合成摘要"):
    run = store.create_run(topic_id, "fixture")
    store.update_run(run["id"], status="running")
    store.add_candidate(run["id"], {"url": url, "title": title}, "synthetic", url)
    candidate = store.list_candidates(run["id"])[0]
    store.update_candidate(run["id"], candidate["id"], read_status="read", document={
        "url": url, "final_url": url, "body": body,
        "paragraphs": [{"id": "p1", "text": body}], "metadata": {"extractor_version": "synthetic"},
    })
    note = {"title": title, "decision": "include", "reason": "synthetic test input",
            "summary": [{"text": summary, "evidence_ids": ["e1"]}],
            "key_points": [{"text": summary, "evidence_ids": ["e1"]}],
            "evidence": [{"id": "e1", "paragraph_id": "p1", "quote": body[:80]}],
            "limitations": ["Synthetic input"], "tags": []}
    store.archive(run["id"], candidate["id"], note)
    store.update_run(run["id"], status="completed")
    return next(d for d in store.list_documents(topic_id) if d["canonical_url"] == url)


def setup_library(tmp_path, **settings):
    from topicwatch.library_tools import LibraryTools
    store = Store(tmp_path)
    topic = store.create_topic({"title": "资料库", "description": "用于合成测试的独立主题资料库"})
    return store, topic["id"], LibraryTools(store, Settings(data_dir=tmp_path, **settings))


def test_search_current_body_notes_title_pagination_and_topic_isolation(tmp_path):
    store, topic, tools = setup_library(tmp_path)
    first = archive(store, topic, "https://example.org/1", "正文独有中文词，标题笔记没有")
    archive(store, topic, "https://example.org/2", "完全不同的正文", summary="笔记专有内容")
    archive(store, topic, "https://example.org/3", "第三篇正文", title="标题专用")
    assert tools.search(topic, "独有中文词")["items"][0]["id"] == first["id"]
    assert "独有中文词" in tools.search(topic, "独有中文词")["items"][0]["match_snippet"]
    assert len(tools.search(topic, "笔记专有")["items"]) == 1
    assert len(tools.search(topic, "标题专用")["items"]) == 1
    page = tools.search(topic, "", limit=2)
    assert len(page["items"]) == 2 and page["has_more"]
    assert len(tools.search(topic, "", limit=2, offset=2)["items"]) == 1
    archive(store, topic, "https://example.org/1", "更新版本专有内容")
    assert not tools.search(topic, "独有中文词")["items"]
    assert tools.search(topic, "更新版本专有")["items"][0]["id"] == first["id"]
    other = store.create_topic({"title": "其他", "description": "另一主题不能混入当前主题结果"})["id"]
    assert tools.search(other, "更新版本专有")["items"] == []


def test_near_duplicates_compare_current_bodies_not_titles_and_keep_originals(tmp_path):
    store, topic, tools = setup_library(tmp_path)
    body = "检索增强生成系统先召回相关文档，然后根据引用证据生成答案。实验比较不同检索策略，报告支持率和检索延迟。"
    a = archive(store, topic, "https://example.org/a", body, title="甲")
    b = archive(store, topic, "https://example.org/b", body + "另有附录。", title="乙")
    archive(store, topic, "https://example.org/c", "火星地质研究发现陨石撞击坑，观测轨道的周期和大气变化。", title="甲")
    before = store.list_documents(topic)
    pairs = tools.near_duplicates(topic)
    assert len(pairs) == 1
    assert {pairs[0]['left_id'], pairs[0]['right_id']} == {a['id'], b['id']}
    assert pairs[0]['score'] >= 0.8
    assert '5-gram' in pairs[0]['reason'] and '0.8' in pairs[0]['reason']
    assert store.list_documents(topic) == before
    archive(store, topic, "https://example.org/b", "现在报道海洋浮游生物调查，与语言模型研究完全无关。")
    assert tools.near_duplicates(topic) == []


def test_search_reads_late_body_and_rejects_escape_and_symlink(tmp_path):
    store, topic, tools = setup_library(tmp_path / 'data')
    doc = archive(store, topic, "https://example.org/a", "早" * 70000 + "尾部独有词")
    assert tools.search(topic, "尾部独有词")['items'][0]['id'] == doc['id']
    outside = tmp_path / 'secret.txt'
    outside.write_text('不应读到的秘密')
    with store.connection() as db:
        row = db.execute('SELECT payload FROM document_versions WHERE id=?', (doc['current_version_id'],)).fetchone()
        version = json.loads(row[0])
        original = version['body_path']
        version['body_path'] = str(outside)
        db.execute('UPDATE document_versions SET payload=? WHERE id=?', (json.dumps(version), doc['current_version_id']))
    assert tools.search(topic, '不应读到')['items'] == []
    with store.connection() as db:
        version['body_path'] = original
        db.execute('UPDATE document_versions SET payload=? WHERE id=?', (json.dumps(version), doc['current_version_id']))
    path = store.data_dir / original
    path.unlink()
    path.symlink_to(outside)
    result = tools.search(topic, '不应读到')
    assert result['items'] == [] and result['unavailable_document_ids'] == [doc['id']]


class ClusterProvider:
    """Explicit injected synthetic model response; never a live-model claim."""
    _model = 'synthetic-cluster-model'
    _model_url = 'https://models.example/v1/chat/completions'
    _llm_key = 'test-secret'

    def __init__(self, mutate=None):
        self.calls = []
        self.mutate = mutate

    async def _post_json(self, url, key, payload):
        self.calls.append(payload)
        docs = json.loads(payload['messages'][1]['content'])['documents']
        selected = docs[:2]
        group = {'label': '合成语义主题', 'relation': 'related_topic',
                 'document_ids': [d['id'] for d in selected],
                 'reason': '两份文档讨论相同研究方法。',
                 'evidence': [{'document_id': d['id'], 'version_id': d['version_id'],
                               'quote': d['evidence'][0]['quote']} for d in selected]}
        result = {'groups': [group]}
        if self.mutate:
            self.mutate(result)
        return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(result)}}]}


async def test_cluster_one_call_persistent_job_evidence_and_reversible_groups(tmp_path):
    from topicwatch.library_tools import LibraryTools
    store, topic, tools = setup_library(tmp_path)
    a = archive(store, topic, 'https://example.org/a', '向量检索通过嵌入空间相似度寻找相关文档。')
    b = archive(store, topic, 'https://example.org/b', '文档向量化后可以使用近邻搜索召回相关段落。')
    before = store.list_documents(topic)
    provider = ClusterProvider()
    result = await tools.cluster(topic, provider=provider)
    assert result['status'] == 'completed'
    assert result['model_calls'] == result['max_model_calls'] == len(provider.calls) == 1
    assert result['model'] == provider._model and result['inference_provenance'] == 'injected_provider'
    assert set(result['groups'][0]['document_ids']) == {a['id'], b['id']}
    assert result['groups'][0]['evidence']
    assert result['groups'][0]['relation'] == 'related_topic'
    again = LibraryTools(Store(tmp_path), tools.settings)
    assert again.get_clusters(topic) == result
    with store.connection() as db:
        job = json.loads(db.execute('SELECT payload FROM p1_library_jobs WHERE id=?', (result['job_id'],)).fetchone()[0])
        assert job['status'] == 'completed' and job['model_calls'] == 1
    archive(store, topic, 'https://example.org/a', '更新后的独立内容，旧聚类已经不能代表新版本。')
    stale = again.get_clusters(topic)
    assert stale['status'] == 'stale' and stale['stale'] is True
    again.clear_clusters(topic)
    assert again.get_clusters(topic)['groups'] == []
    assert again.get_clusters(topic)['status'] == 'not_run'
    assert len(store.list_documents(topic)) == len(before)


@pytest.mark.parametrize('mutation', [
    lambda r: r['groups'][0]['document_ids'].append('invented-document'),
    lambda r: r['groups'][0]['document_ids'].pop(),
    lambda r: r['groups'].append(r['groups'][0].copy()),
    lambda r: r['groups'][0]['evidence'][0].update(version_id='historical-version'),
    lambda r: r['groups'][0]['evidence'][0].update(quote='凭空编造的实体与实验'),
    lambda r: r['groups'][0]['evidence'].pop(),
    lambda r: r['groups'][0].update(label=''),
    lambda r: r.update(invented_entity='extra'),
    lambda r: r['groups'][0].pop('relation'),
    lambda r: r['groups'][0].update(relation='duplicate'),
    lambda r: r['groups'][0].update(relation='SAME_WORK'),
    lambda r: r['groups'][0].update(relation=None),
    lambda r: r['groups'][0].update(relation=['same_work']),
])
async def test_cluster_rejects_unbound_or_ambiguous_model_output_without_retry(tmp_path, mutation):
    store, topic, tools = setup_library(tmp_path)
    archive(store, topic, 'https://example.org/a', '正文甲提供了真实的当前版本引文。')
    archive(store, topic, 'https://example.org/b', '正文乙同样提供了当前版本引文。')
    provider = ClusterProvider(mutation)
    result = await tools.cluster(topic, provider=provider)
    assert result['status'] == 'unavailable' and result['groups'] == []
    assert result['model_calls'] == len(provider.calls) == 1


async def test_cluster_rejects_document_from_another_topic(tmp_path):
    store, topic, tools = setup_library(tmp_path)
    archive(store, topic, 'https://example.org/a', '当前主题正文甲。')
    archive(store, topic, 'https://example.org/b', '当前主题正文乙。')
    other = store.create_topic({'title': '其他主题', 'description': '其他主题资料不可出现在本次聚类中'})['id']
    foreign = archive(store, other, 'https://example.org/c', '其他主题的正文丙。')
    def mutate(result):
        result['groups'][0]['document_ids'][0] = foreign['id']
        result['groups'][0]['evidence'][0].update(document_id=foreign['id'],
                                                version_id=foreign['current_version_id'])
    result = await tools.cluster(topic, provider=ClusterProvider(mutate))
    assert result['status'] == 'unavailable'
    assert tools.get_clusters(other)['status'] == 'not_run'


async def test_cluster_context_is_bounded_and_selection_rotates_fairly(tmp_path):
    store, topic, tools = setup_library(tmp_path)
    for i in range(24):
        archive(store, topic, f'https://example.org/{i}', f'第{i}篇' + '正文引文内容' * 1000,
                title='标题' * 200, summary='长摘要' * 1500)
    providers = [ClusterProvider(), ClusterProvider()]
    results = [await tools.cluster(topic, provider=p) for p in providers]
    selected = []
    for result, provider in zip(results, providers):
        assert result['status'] == 'completed' and result['truncated']
        messages = provider.calls[0]['messages']
        assert sum(len(m['content']) for m in messages) <= 48000
        docs = json.loads(messages[1]['content'])['documents']
        assert len(docs) == 20
        assert all(d['summary'] and d['evidence'] for d in docs)
        selected.append({d['id'] for d in docs})
    assert len(selected[0] | selected[1]) == 24


async def test_fixture_does_not_call_live_provider_and_empty_library_not_run(tmp_path, monkeypatch):
    store, topic, tools = setup_library(tmp_path, mode='fixture')
    archive(store, topic, 'https://example.org/a', '合成输入正文甲')
    archive(store, topic, 'https://example.org/b', '合成输入正文乙')
    import topicwatch.library_tools as module
    def forbidden(*args):
        pytest.fail('fixture must not construct a live provider')
    monkeypatch.setattr(module, 'LiveProvider', forbidden)
    result = await tools.cluster(topic)
    assert result['status'] == 'not_run' and result['model_calls'] == 0
    assert result['inference_provenance'] == 'not_run'
    other = store.create_topic({'title': '空主题', 'description': '没有归档资料的合成测试主题'})['id']
    provider = ClusterProvider()
    result = await tools.cluster(other, provider=provider)
    assert result['status'] == 'not_run' and not provider.calls


class WaitingProvider(ClusterProvider):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def _post_json(self, url, key, payload):
        self.started.set()
        await self.release.wait()
        return await super()._post_json(url, key, payload)


def pair_library(tmp_path):
    store, topic, tools = setup_library(tmp_path)
    archive(store, topic, 'https://example.org/a', '第一篇当前版本的文档内容。')
    archive(store, topic, 'https://example.org/b', '第二篇当前版本的文档内容。')
    return store, topic, tools


async def test_cluster_cancel_persists_consumed_call_and_never_resumes_it(tmp_path):
    _store, topic, tools = pair_library(tmp_path)
    provider = WaitingProvider()
    task = asyncio.create_task(tools.cluster(topic, provider=provider))
    await provider.started.wait()
    running = tools.get_clusters(topic)
    assert running['status'] == 'running' and running['model_calls'] == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    result = tools.get_clusters(topic)
    assert result['status'] == 'cancelled' and result['model_calls'] == 1
    assert result['groups'] == []


async def test_cluster_concurrent_request_shares_running_job_and_clear_discards_late_result(tmp_path):
    store, topic, tools = pair_library(tmp_path)
    provider = WaitingProvider()
    task = asyncio.create_task(tools.cluster(topic, provider=provider))
    await provider.started.wait()
    running = tools.get_clusters(topic)
    second = ClusterProvider()
    concurrent = await tools.cluster(topic, provider=second)
    assert concurrent['job_id'] == running['job_id'] and not second.calls
    tools.clear_clusters(topic)
    provider.release.set()
    await task
    assert tools.get_clusters(topic)['status'] == 'not_run'
    with store.connection() as db:
        saved = json.loads(db.execute('SELECT payload FROM p1_library_jobs WHERE id=?',
                                     (running['job_id'],)).fetchone()[0])
    assert saved['status'] == 'cleared' and saved['groups'] == []


async def test_cluster_timeout_is_unavailable_single_call_and_run_budgets_unchanged(tmp_path):
    store, topic, tools = pair_library(tmp_path)
    before = store.list_runs(topic)
    tools.CLUSTER_TIMEOUT_SECONDS = 0.01
    result = await tools.cluster(topic, provider=WaitingProvider())
    assert result['status'] == 'unavailable' and result['model_calls'] == 1
    assert result['groups'] == []
    assert store.list_runs(topic) == before


async def test_cluster_version_change_during_inference_marks_stale(tmp_path):
    store, topic, tools = pair_library(tmp_path)
    provider = WaitingProvider()
    task = asyncio.create_task(tools.cluster(topic, provider=provider))
    await provider.started.wait()
    archive(store, topic, 'https://example.org/a', '正文已经更新，先前推理输入已过期。')
    provider.release.set()
    result = await task
    assert result['status'] == 'stale' and result['stale']


async def test_expired_persistent_job_becomes_unavailable_without_replay(tmp_path):
    from topicwatch.library_tools import LibraryTools
    store, topic, tools = pair_library(tmp_path)
    provider = WaitingProvider()
    task = asyncio.create_task(tools.cluster(topic, provider=provider))
    await provider.started.wait()
    job = tools.get_clusters(topic)
    job['created_at'] = '2000-01-01T00:00:00+00:00'
    with store.connection() as db:
        db.execute('UPDATE p1_library_clusters SET payload=? WHERE topic_id=?', (json.dumps(job), topic))
        db.execute('UPDATE p1_library_jobs SET payload=? WHERE id=?', (json.dumps(job), job['job_id']))
    restarted = LibraryTools(Store(tmp_path), tools.settings)
    result = restarted.get_clusters(topic)
    assert result['status'] == 'unavailable' and result['model_calls'] == 1
    provider.release.set()
    await task
    assert restarted.get_clusters(topic)['status'] == 'unavailable'


async def test_context_failure_is_durable_unavailable_without_model_call(tmp_path):
    store, topic, tools = pair_library(tmp_path)
    document = store.list_documents(topic)[0]
    with store.connection() as db:
        row = db.execute('SELECT payload FROM topic_documents WHERE topic_id=? AND document_id=?',
                         (topic, document['id'])).fetchone()
        membership = json.loads(row[0])
        membership['note']['evidence'][0]['quote'] = '不存在于当前版本的引文'
        db.execute('UPDATE topic_documents SET payload=? WHERE topic_id=? AND document_id=?',
                   (json.dumps(membership), topic, document['id']))
    provider = ClusterProvider()
    result = await tools.cluster(topic, provider=provider)
    assert result['status'] == 'unavailable' and result['model_calls'] == 0
    assert not provider.calls and tools.get_clusters(topic) == result


async def test_late_result_after_suppressed_timeout_is_discarded(tmp_path):
    _store, topic, tools = pair_library(tmp_path)
    tools.CLUSTER_TIMEOUT_SECONDS = 0.01
    class LateProvider(ClusterProvider):
        async def _post_json(self, url, key, payload):
            try:
                await asyncio.sleep(0.1)
            except asyncio.CancelledError:
                pass
            return await super()._post_json(url, key, payload)
    provider = LateProvider()
    result = await tools.cluster(topic, provider=provider)
    assert result['status'] == 'unavailable' and result['groups'] == []
    assert result['model_calls'] == len(provider.calls) == 1


async def test_clear_before_dispatch_prevents_model_call(tmp_path, monkeypatch):
    _store, topic, tools = pair_library(tmp_path)
    original = tools._cluster_inputs
    def clearing(*args):
        result = original(*args)
        tools.clear_clusters(topic)
        return result
    monkeypatch.setattr(tools, '_cluster_inputs', clearing)
    provider = ClusterProvider()
    result = await tools.cluster(topic, provider=provider)
    assert result['status'] == 'not_run' and not provider.calls


async def test_current_quote_whitespace_follows_archive_validation(tmp_path):
    store, topic, tools = pair_library(tmp_path)
    document = store.list_documents(topic)[0]
    with store.connection() as db:
        row = db.execute('SELECT payload FROM document_versions WHERE id=?',
                         (document['current_version_id'],)).fetchone()
        version = json.loads(row[0])
        version['paragraphs'][0]['text'] = '第一篇\n当前版本的文档内容。'
        db.execute('UPDATE document_versions SET payload=? WHERE id=?',
                   (json.dumps(version), document['current_version_id']))
        row = db.execute('SELECT payload FROM topic_documents WHERE topic_id=? AND document_id=?',
                         (topic, document['id'])).fetchone()
        membership = json.loads(row[0])
        membership['note']['evidence'][0]['quote'] = '第一篇 当前版本的文档内容。'
        db.execute('UPDATE topic_documents SET payload=? WHERE topic_id=? AND document_id=?',
                   (json.dumps(membership), topic, document['id']))
    result = await tools.cluster(topic, provider=ClusterProvider())
    assert result['status'] == 'completed'


async def test_legacy_group_is_read_as_related_topic_without_identity_upgrade(tmp_path):
    store, topic, tools = pair_library(tmp_path)
    result = await tools.cluster(topic, provider=ClusterProvider())
    result['groups'][0].pop('relation')
    result['groups'][0]['label'] = '相同作品标题也不能升级旧历史'
    with store.connection() as db:
        db.execute('UPDATE p1_library_clusters SET payload=? WHERE topic_id=?', (json.dumps(result), topic))
    loaded = tools.get_clusters(topic)
    assert loaded['groups'][0]['relation'] == 'related_topic'
    assert loaded['groups'][0]['evidence'] == result['groups'][0]['evidence']


@pytest.mark.parametrize('relation', ['same_work', 'related_topic'])
async def test_explicit_relation_is_preserved_as_candidate_with_originals(tmp_path, relation):
    store, topic, tools = pair_library(tmp_path)
    before = store.list_documents(topic)
    result = await tools.cluster(topic, provider=ClusterProvider(
        lambda r: r['groups'][0].update(relation=relation)))
    assert result['status'] == 'completed'
    assert result['groups'][0]['relation'] == relation
    assert result['relation_status'] == 'candidate'
    assert store.list_documents(topic) == before


async def test_current_metadata_and_paragraph_identity_are_supplied_and_citable(tmp_path):
    store, topic, tools = pair_library(tmp_path)
    current = store.list_documents(topic)[0]
    identity = '青鹭项目由林甲提出，作品号QL-17；特有协议使用17个传感器及三阶段校准。'
    with store.connection() as db:
        version = json.loads(db.execute('SELECT payload FROM document_versions WHERE id=?',
                                       (current['current_version_id'],)).fetchone()[0])
        version['metadata'].update(author='林甲', doi='synthetic:QL-17')
        version['paragraphs'].append({'id': 'p2', 'text': identity})
        db.execute('UPDATE document_versions SET payload=? WHERE id=?',
                   (json.dumps(version), current['current_version_id']))
    def cite_identity(result):
        item = next(e for e in result['groups'][0]['evidence'] if e['document_id'] == current['id'])
        item['quote'] = identity
        result['groups'][0]['relation'] = 'same_work'
    provider = ClusterProvider(cite_identity)
    result = await tools.cluster(topic, provider=provider)
    assert result['status'] == 'completed'
    inputs = json.loads(provider.calls[0]['messages'][1]['content'])['documents']
    supplied = next(d for d in inputs if d['id'] == current['id'])
    assert supplied['metadata']['author'] == '林甲'
    assert supplied['metadata']['doi'] == 'synthetic:QL-17'
    assert any(e['paragraph_id'] == 'p2' and e['quote'] == identity for e in supplied['evidence'])


@pytest.mark.parametrize('same_title', [True, False])
async def test_stub_related_papers_are_not_upgraded_by_title_or_theme(tmp_path, same_title):
    # Contract test with an explicit stub classification, not a model accuracy test.
    store, topic, tools = setup_library(tmp_path)
    archive(store, topic, 'https://example.org/alpha', '甲作者作品A使用稀疏检索评估中文问答。', title='问答检索')
    archive(store, topic, 'https://example.org/beta', '乙作者独立作品B使用稠密检索评估中文问答。',
            title='问答检索' if same_title else '另一项问答研究')
    result = await tools.cluster(topic, provider=ClusterProvider())
    assert result['status'] == 'completed'
    assert result['groups'][0]['relation'] == 'related_topic'

