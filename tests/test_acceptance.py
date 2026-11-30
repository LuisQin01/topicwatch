"""Cross-module acceptance: real app/runtime/provider/SQLite/files, synthetic inputs only."""
import importlib.util
import time


def test_fixture_web_to_archive_and_repeat(tmp_path):
    assert importlib.util.find_spec('topicwatch.app') is not None, 'web integration not implemented'
    from fastapi.testclient import TestClient

    from topicwatch.app import create_app
    from topicwatch.config import Settings

    settings = Settings(mode='fixture', data_dir=tmp_path)
    app = create_app(settings=settings)
    with TestClient(app, base_url='http://127.0.0.1:8765',
                    headers={'Origin': 'http://127.0.0.1:8765'}) as client:
        response = client.post('/api/topics', json={
            'title': 'Agent 评测', 'description': '搜集可复现的 AI Agent 评测方法与可靠性实验',
            'language_preference': 'any', 'allowed_domains': [], 'max_new_items': 5})
        assert response.status_code == 201, response.text
        topic = response.json()
        if 'topic' in topic:
            topic = topic['topic']
        summaries = []
        for _ in range(2):
            created = client.post(f'/api/topics/{topic["id"]}/runs', json={})
            assert created.status_code in {200, 201, 202}, created.text
            run = created.json()
            if 'run' in run:
                run = run['run']
            deadline = time.monotonic() + 15
            while run['status'] in {'queued', 'running', 'stopping'} and time.monotonic() < deadline:
                time.sleep(0.01)
                response = client.get(f'/api/runs/{run["id"]}')
                assert response.status_code == 200, response.text
                run = response.json()
            assert run['status'] in {'completed', 'completed_with_warnings'}, run
            result = client.get(f'/api/runs/{run["id"]}/results')
            assert result.status_code == 200, result.text
            summaries.append(result.json())
            assert (tmp_path / 'runs' / run['id'] / 'results.json').is_file()
            assert (tmp_path / 'runs' / run['id'] / 'brief.md').is_file()
        documents = client.get(f'/api/topics/{topic["id"]}/documents').json()
        documents = documents['items'] if isinstance(documents, dict) else documents
        assert documents, 'fixture did not produce archived documents'
        notes = list((tmp_path / 'topics' / topic['id'] / 'notes').glob('*.md'))
        assert len(notes) == len(documents)
        assert summaries[0]['counters']['new'] > 0
        assert summaries[1]['counters']['new'] == 0
        assert summaries[1]['counters']['duplicate'] > 0
        detail = client.get(f'/api/documents/{documents[0]["id"]}', params={'topic_id': topic['id']})
        assert detail.status_code == 200, detail.text
        assert 'evidence' in detail.text
