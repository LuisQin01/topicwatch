import base64

from fastapi.testclient import TestClient

from topicwatch.app import create_app
from topicwatch.config import Settings
from topicwatch.store import Store


def test_workspace_import_review_archive_and_fulltext_roundtrip(tmp_path):
    settings = Settings(mode="fixture", data_dir=tmp_path)
    store = Store(tmp_path)
    app = create_app(settings, store)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        topic = client.post('/api/topics', json={
            'title': 'Imported research', 'description': 'Study practical evidence tracking methods.'}).json()
        root = '/api/topics/' + topic['id']
        page = client.get('/topics/' + topic['id'] + '/workspace')
        assert page.status_code == 200
        assert '定时更新' in page.text and '/static/p1.js' in page.text
        assert client.get(root + '/schedule').json()['enabled'] is False
        payload = {'filename': 'evidence.md', 'kind': 'markdown', 'content_base64': base64.b64encode(
            b'# Evidence tracking\n\nEvery research claim requires a directly supporting quotation.\n\n'
            b'Rarebodyword appears outside the generated two-claim summary.\n\n'
            b'A body-only identifier, hiddenbodymarker, proves full text is searchable.').decode()}
        prepared = client.post(root + '/imports', json=payload)
        assert prepared.status_code == 201, prepared.text
        identifier = prepared.json()['id']
        run = client.post(root + '/imports/' + identifier + '/submit', json={}).json()
        result = client.portal.call(app.state.runtime.wait, run['id'])
        assert result['counters']['new'] == 1
        assert result['budget']['search_calls'] == 0
        repeated = client.post(root + '/imports/' + identifier + '/submit', json={}).json()
        assert repeated['id'] == run['id']
        hits = client.get(root + '/search', params={'query': 'hiddenbodymarker'}).json()
        assert len(hits['items']) == 1
        assert 'evidence.md' in client.get('/topics/' + topic['id'] + '/documents',
                                          params={'query': 'hiddenbodymarker'}).text
        doc = hits['items'][0]
        quality = client.put(root + '/documents/' + doc['id'] + '/quality', json={
            'labels': ['needs_verification'], 'note': 'User supplied; not independently confirmed.'})
        assert quality.status_code == 200
        assert quality.json()['annotation']['attribution'] == 'user'
        assert 'local_upload' in quality.json()['automatic_labels']
        html = client.get('/documents/' + doc['id'], params={'topic_id': topic['id']}).text
        assert 'href="https://imports.topicwatch.invalid' not in html
        assert len(client.get(root + '/imports').json()['items']) == 1


def test_schedule_reminders_sources_scoping_and_origin(tmp_path):
    app = create_app(Settings(mode='fixture', data_dir=tmp_path), Store(tmp_path))
    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        topic = client.post('/api/topics', json={'title': 'Scheduling', 'description': 'Study timed updates.'}).json()
        root = '/api/topics/' + topic['id']
        assert client.put(root + '/schedule', json={'enabled': False, 'interval_minutes': 30}).status_code == 200
        assert client.get(root + '/schedule').json()['interval_minutes'] == 30
        reminder = client.post(root + '/reminders', json={'title': 'Review materials', 'due_at': '2020-01-01T00:00:00Z'})
        assert reminder.status_code == 201
        assert client.get(root + '/reminders').json()['items'][0]['due'] is True
        assert client.post(root + '/reminders/' + reminder.json()['id'] + '/ack', json={}).json()['acknowledged']
        assert client.put(root + '/sources', json={'provider': 'arxiv'}).status_code == 200
        assert client.get(root + '/sources').json()['provider'] == 'arxiv'
        assert client.put(root + '/sources', json={'provider': 'crossref'}, headers={'Origin': 'https://evil.test'}).status_code == 403
        assert client.get(root + '/sources').json()['provider'] == 'arxiv'
        assert client.get('/api/topics/missing/schedule').status_code == 404
        assert client.post(root + '/reminders', json={'title': '', 'due_at': 'bad'}).status_code == 422
        assert client.post(root + '/imports', json={'filename': '../bad', 'kind': 'markdown', 'content_base64': '!!'}).status_code == 422
        check = client.post(root + '/link-checks', json={}).json()
        assert check['status'] == 'not_run_fixture'
        assert client.get(root + '/link-checks').json()['items'][0]['id'] == check['id']
        assert client.get(root + '/clusters').json()['status'] == 'not_run'
