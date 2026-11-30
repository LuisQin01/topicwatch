from fastapi.testclient import TestClient

from topicwatch import cli


def test_serve_custom_port_matches_local_request_security(tmp_path, monkeypatch):
    monkeypatch.setenv('TOPICWATCH_DATA_DIR', str(tmp_path))
    monkeypatch.setenv('TOPICWATCH_MODE', 'fixture')

    def run(app, *, host, port, workers):
        assert host == '127.0.0.1'
        assert port == 18765
        with TestClient(app, base_url='http://127.0.0.1:18765') as client:
            response = client.get('/health')
            assert response.status_code == 200, response.text
            assert response.json()['mode'] == 'fixture'
            assert client.get('/health', headers={'host': '127.0.0.1:8765'}).status_code == 403
    monkeypatch.setattr('uvicorn.run', run)
    assert cli.main(['serve', '--port', '18765']) == 0
