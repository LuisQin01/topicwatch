from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient


class MemoryStore:
    def __init__(self):
        self.topics = {}
        self.runs = {}
        self.events = {}
        self.documents = {}

    def create_topic(self, payload):
        topic = dict(payload, id=str(uuid4()), revision=1)
        self.topics[topic['id']] = topic
        return topic

    def list_topics(self):
        return list(self.topics.values())

    def get_topic(self, topic_id):
        return self.topics[topic_id]

    def update_topic(self, topic_id, payload):
        topic = self.get_topic(topic_id)
        topic.update(payload)
        topic['revision'] += 1
        return topic

    def get_run(self, run_id):
        return self.runs[run_id]

    def list_runs(self, topic_id=None):
        return [r for r in self.runs.values() if not topic_id or r['topic_id'] == topic_id]

    def list_events(self, run_id, after_seq=0, limit=100):
        self.get_run(run_id)
        return [e for e in self.events.get(run_id, []) if e['seq'] > after_seq][:limit]

    def list_documents(self, topic_id, query=''):
        self.get_topic(topic_id)
        return [d for d in self.documents.values() if d['topic_id'] == topic_id and query in d['title']]

    def get_document(self, document_id, topic_id):
        d = self.documents[document_id]
        if d['topic_id'] != topic_id:
            raise KeyError(document_id)
        return d

    def get_brief(self, run_id):
        self.get_run(run_id)
        return '# 本次阅读简报\n<svg onload=alert(1)>'

    def get_results(self, run_id):
        return dict(self.get_run(run_id), items=[])


class MemoryRuntime:
    def __init__(self, store):
        self.store = store
        self.started = False
        self.closed = False
        self.keys = {}

    async def start(self):
        self.started = True

    async def close(self):
        self.closed = True

    async def enqueue(self, topic_id, idempotency_key=None):
        self.store.get_topic(topic_id)
        if (topic_id, idempotency_key) in self.keys:
            return self.keys[topic_id, idempotency_key]
        if any(r['status'] in ('queued', 'running', 'stopping', 'interrupted') for r in self.store.list_runs(topic_id)):
            raise RuntimeError('active run')
        run = {'id': str(uuid4()), 'topic_id': topic_id, 'status': 'queued', 'phase': 'planning', 'mode': 'fixture',
                   'stop_reason': None, 'counters': {}, 'budget': {'search_calls': 5}, 'config_snapshot': {}}
        self.store.runs[run['id']] = run
        if idempotency_key:
            self.keys[topic_id, idempotency_key] = run
        return run

    async def cancel(self, run_id):
        run = self.store.get_run(run_id)
        run['status'] = 'cancelled'
        return run

    async def resume(self, run_id):
        run = self.store.get_run(run_id)
        if run['status'] != 'interrupted':
            raise RuntimeError('only interrupted runs can resume')
        run['status'] = 'queued'
        return run


PAYLOAD = {'title': 'Agent 评测', 'description': '收集有可复现实验和正文证据的评测方法',
           'language_preference': 'zh', 'allowed_domains': [], 'max_new_items': 5}


@pytest.fixture
def setup_app(tmp_path):
    from topicwatch.app import create_app
    store = MemoryStore()
    runtime = MemoryRuntime(store)
    settings = SimpleNamespace(mode='fixture', data_dir=tmp_path, host='127.0.0.1', port=8765)
    app = create_app(settings=settings, store=store, runtime=runtime)
    return app, store, runtime


@pytest.fixture
def client(setup_app):
    app, _, _ = setup_app
    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        yield client


def test_lifespan_and_topic_create_edit(setup_app):
    app, _store, runtime = setup_app
    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        assert runtime.started
        response = client.post('/api/topics', json=PAYLOAD)
        assert response.status_code == 201
        topic = response.json()
        assert topic['title'] == PAYLOAD['title']
        detail = client.get('/api/topics/' + topic['id']).json()
        assert detail['revision'] == 1
        response = client.patch('/api/topics/' + topic['id'], json={'title': '更新主题'})
        assert response.status_code == 200
        assert response.json()['revision'] == 2
        assert client.get('/api/topics').json()['items'][0]['title'] == '更新主题'
        assert client.get('/health').json()['mode'] == 'fixture'
    assert runtime.closed


@pytest.mark.parametrize('headers,body,status', [
    ({'Host': 'attacker.example:8765'}, {}, 403),
    ({'Host': '127.0.0.1:9999'}, {}, 403),
    ({'Origin': 'https://evil.example'}, {}, 403),
    ({'Origin': 'http://127.0.0.1:9999'}, {}, 403),
    ({'Origin': 'null'}, {}, 403),
    ({'Origin': 'http://127.0.0.1:8765/evil'}, {}, 403),
    ({'Sec-Fetch-Site': 'cross-site'}, {}, 403),
    ({'Content-Type': 'text/plain'}, '{}', 415),
    ({'Origin': 'http://127.0.0.1:8765'}, PAYLOAD, 201),
])
def test_local_request_protection(client, setup_app, headers, body, status):
    response = client.post('/api/topics', headers=headers,
                           **({'content': body} if isinstance(body, str) else {'json': body}))
    assert response.status_code == status
    assert 'access-control-allow-origin' not in response.headers
    if status != 201:
        assert not setup_app[1].topics
        assert response.json()['error']['message']


def test_chinese_pages_escape_untrusted_content_and_show_evidence(client, setup_app):
    _, store, _ = setup_app
    attack = '<img src=x onerror=alert(1)>'
    topic = store.create_topic(dict(PAYLOAD, title=attack))
    topic_id = topic['id']
    run = client.post(f'/api/topics/{topic_id}/runs', json={}).json()
    doc_id = str(uuid4())
    store.documents[doc_id] = {'id': doc_id, 'topic_id': topic_id, 'title': attack,
        'canonical_url': 'javascript:alert(1)', 'source_domain': 'example.org',
        'note': {'title': attack, 'reason': '相关', 'summary': [{'text': attack, 'evidence_ids': ['e1']}],
              'key_points': [], 'evidence': [{'id': 'e1', 'paragraph_id': 'p001', 'quote': attack}],
              'limitations': ['未独立核实'], 'tags': []},
        'versions': [{'id': 'v1', 'content_hash': 'abc', 'fetched_at': '2026-01-01',
                      'metadata': {'author': '示例作者', 'published_date': None, 'language': 'zh'},
                      'paragraphs': [{'id': 'p001', 'text': '可复核的版本正文甲'}]}]}
    for path in ['/', f'/topics/{topic_id}', f'/runs/{run["id"]}',
                 f'/topics/{topic_id}/documents', f'/documents/{doc_id}?topic_id={topic_id}']:
        response = client.get(path)
        assert response.status_code == 200, path
        assert 'fixture' in response.text and '合成' in response.text
        assert attack not in response.text
        assert 'script-src' in response.headers['content-security-policy']
    detail = client.get(f'/documents/{doc_id}?topic_id={topic_id}').text
    assert '&lt;img' in detail and 'p001' in detail and 'v1' in detail
    assert '可复核的版本正文甲' in detail and '示例作者' in detail
    assert 'href="javascript:' not in detail
    home = client.get('/').text
    assert '创建主题' in home and '<label' in home
    assert client.get('/static/app.js').status_code == 200
    assert client.get('/topics/missing').status_code == 404
    assert client.get(f'/api/topics/{topic_id}/documents?query=no-match').json()['items'] == []
    assert client.get(f'/api/documents/{doc_id}?topic_id={topic_id}').json()['versions'][0]['id'] == 'v1'


def test_real_fixture_runtime_archives_and_serves_evidence(tmp_path):
    from topicwatch.app import create_app
    from topicwatch.config import Settings
    settings = Settings(mode='fixture', data_dir=tmp_path)
    app = create_app(settings=settings)
    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        topic = client.post('/api/topics', json=PAYLOAD).json()
        run = client.post(f'/api/topics/{topic["id"]}/runs', json={}).json()
        finished = client.portal.call(app.state.runtime.wait, run['id'])
        assert finished['status'] in ('completed', 'completed_with_warnings'), finished
        assert finished['counters']['new'] > 0
        documents = client.get(f'/api/topics/{topic["id"]}/documents').json()['items']
        assert documents
        detail = client.get(f'/api/documents/{documents[0]["id"]}?topic_id={topic["id"]}').json()
        assert detail['note']['evidence'] and detail['versions']
        for url in [f'/topics/{topic["id"]}/documents',
                    f'/documents/{documents[0]["id"]}?topic_id={topic["id"]}', f'/runs/{run["id"]}']:
            assert client.get(url).status_code == 200
        assert client.get(f'/api/runs/{run["id"]}/brief').json()['partial'] is False
        again = client.post(f'/api/topics/{topic["id"]}/runs', json={}).json()
        second = client.portal.call(app.state.runtime.wait, again['id'])
        assert second['counters']['duplicate'] > 0
        assert second['counters']['new'] == 0


def test_actions_reject_mode_override_and_malformed_json(client, setup_app):
    topic_id = client.post('/api/topics', json=PAYLOAD).json()['id']
    path = f'/api/topics/{topic_id}/runs'
    assert client.post(path, json={'mode': 'live'}).status_code == 422
    assert client.post(path, content='{bad', headers={'Content-Type': 'application/json'}).status_code == 422
    assert not setup_app[1].runs


def test_topic_and_document_pagination_has_more_only_with_extra_item(client, setup_app):
    _, store, _ = setup_app
    for index in range(3):
        store.create_topic(dict(PAYLOAD, title=str(index)))
    page = client.get('/api/topics?limit=2').json()
    assert len(page['items']) == 2 and page['has_more'] is True
    last = client.get('/api/topics?limit=2&offset=1').json()
    assert len(last['items']) == 2 and last['has_more'] is False
    assert client.get('/api/topics?limit=0').status_code == 422
    topic_id = page['items'][0]['id']
    for index in range(3):
        store.documents[str(index)] = {'id': str(index), 'topic_id': topic_id, 'title': '匹配'}
    assert client.get(f'/api/topics/{topic_id}/documents?limit=2').json()['has_more'] is True
    assert client.get(f'/api/topics/{topic_id}/documents?limit=2&offset=1').json()['has_more'] is False


def test_interrupted_conflict_points_to_resumable_run(client, setup_app):
    topic_id = client.post('/api/topics', json=PAYLOAD).json()['id']
    path = f'/api/topics/{topic_id}/runs'
    run = client.post(path, json={}).json()
    setup_app[1].runs[run['id']]['status'] = 'interrupted'
    response = client.post(path, json={})
    assert response.status_code == 409
    assert response.json()['error']['detail']['run_id'] == run['id']


def test_run_workflow_pagination_and_errors(client, setup_app):
    _, store, _ = setup_app
    topic_id = client.post('/api/topics', json=PAYLOAD).json()['id']
    path = f'/api/topics/{topic_id}/runs'
    first = client.post(path, json={}, headers={'Idempotency-Key': 'same'})
    assert first.status_code == 201
    run_id = first.json()['id']
    assert client.post(path, json={}, headers={'Idempotency-Key': 'same'}).json()['id'] == run_id
    conflict = client.post(path, json={})
    assert conflict.status_code == 409
    assert conflict.json()['error']['detail']['run_id'] == run_id
    assert client.get(f'/api/runs/{run_id}').json()['status'] == 'queued'
    store.events[run_id] = [{'seq': i, 'type': 'search_finished'} for i in range(1, 4)]
    page = client.get(f'/api/runs/{run_id}/events?limit=2').json()
    assert page == {'items': store.events[run_id][:2], 'has_more': True, 'next_seq': 2}
    page = client.get(f'/api/runs/{run_id}/events?limit=2&after_seq=2').json()
    assert page['has_more'] is False and page['next_seq'] == 3
    assert client.get(f'/api/runs/{run_id}/events?after_seq=3').json()['next_seq'] == 3
    brief = client.get(f'/api/runs/{run_id}/brief').json()
    assert brief['partial'] is True and '本次阅读简报' in brief['text']
    download = client.get(f'/api/runs/{run_id}/brief?download=true')
    assert 'attachment' in download.headers['content-disposition']
    assert client.get(f'/api/runs/{run_id}/results').json()['mode'] == 'fixture'
    assert client.post(f'/api/runs/{run_id}/cancel', json={}).json()['status'] == 'cancelled'
    assert client.post(f'/api/runs/{run_id}/cancel', json={}).status_code == 200
    assert client.post(f'/api/runs/{run_id}/resume', json={}).status_code == 409
    store.runs[run_id]['status'] = 'interrupted'
    assert client.post(f'/api/runs/{run_id}/resume', json={}).json()['status'] == 'queued'
    for path in ['/api/topics/missing', '/api/runs/missing', '/api/runs/missing/events',
                 '/api/topics/missing/documents', '/api/documents/missing?topic_id=' + topic_id]:
        response = client.get(path)
        assert response.status_code == 404, path
        assert response.json()['error']['code'] == 'not_found'
    assert client.post('/api/topics', json={'title': 'x'}).status_code == 422
    assert client.patch(f'/api/topics/{topic_id}', json={'title': None}).status_code == 422
