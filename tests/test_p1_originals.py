"""Uploaded originals survive parsing, restart and repeat filenames byte-for-byte."""
import base64
import hashlib
import sqlite3

import pytest
from fastapi.testclient import TestClient
from test_providers_reader import text_pdf

from topicwatch.app import create_app
from topicwatch.config import Settings
from topicwatch.imports import ImportService
from topicwatch.store import Store


@pytest.mark.parametrize('kind,filename,content', [
    ('markdown', '原始笔记.md', b'# Original\r\n\r\n    Indentation  and   spacing must survive.\r\n'),
    ('reading_list', 'reading.txt', b'https://example.org/a\r\nhttps://example.org/a#repeat\r\n'),
    ('pdf', 'original.pdf', text_pdf(2)),
])
def test_original_download_is_exact_scoped_and_survives_restart(tmp_path, kind, filename, content):
    settings = Settings(mode='fixture', data_dir=tmp_path)
    store = Store(tmp_path)
    topic = store.create_topic({'title': 'Originals', 'description': 'Preserve uploaded originals.'})['id']
    other = store.create_topic({'title': 'Other', 'description': 'An unrelated topic.'})['id']
    service = ImportService(store, settings)
    first = service.prepare(topic, filename, content, kind)
    second = service.prepare(topic, filename, content, kind)
    assert first['id'] != second['id']
    app = create_app(settings, Store(tmp_path))
    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        for item in (first, second):
            url = f'/api/topics/{topic}/imports/{item["id"]}'
            preview = client.get(url).json()
            assert preview['original_available'] is True
            assert preview['original_sha256'] == hashlib.sha256(content).hexdigest()
            assert preview['original_size'] == len(content)
            downloaded = client.get(url + '/original')
            assert downloaded.status_code == 200
            assert downloaded.content == content
            assert downloaded.headers['content-type'] == 'application/octet-stream'
            assert downloaded.headers['content-disposition'].startswith('attachment;')
            assert downloaded.headers['x-content-type-options'] == 'nosniff'
            assert client.get(f'/api/topics/{other}/imports/{item["id"]}/original').status_code == 404
        assert all(i['original_available'] for i in client.get(f'/api/topics/{topic}/imports').json()['items'])
        assert store.list_documents(topic) == []


def test_legacy_import_does_not_fabricate_original_from_parsed_text(tmp_path):
    settings = Settings(mode='fixture', data_dir=tmp_path)
    app = create_app(settings)
    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        topic = client.post('/api/topics', json={'title': 'Legacy', 'description': 'Keep historical parsed previews.'}).json()['id']
        root = f'/api/topics/{topic}/imports'
        item = client.post(root, json={'filename': 'legacy.md', 'kind': 'markdown',
                           'content_base64': base64.b64encode(b'An older parsed document contains enough evidence text for normal extraction.').decode()}).json()
        with app.state.store.connection() as db:
            db.execute('DELETE FROM p1_import_originals WHERE import_id=?', (item['id'],))
        assert client.get(root + '/' + item['id']).json()['original_available'] is False
        assert client.get(root + '/' + item['id'] + '/original').status_code == 404


def test_original_and_preview_are_one_transaction(tmp_path):
    settings = Settings(mode='fixture', data_dir=tmp_path)
    store = Store(tmp_path)
    topic = store.create_topic({'title': 'Atomic', 'description': 'Preserve all-or-none uploads.'})['id']
    service = ImportService(store, settings)
    with store.connection() as db:
        db.execute("CREATE TRIGGER reject_original BEFORE INSERT ON p1_import_originals "
                   "BEGIN SELECT RAISE(ABORT, 'injected write failure'); END")
    with pytest.raises(sqlite3.IntegrityError):
        service.prepare(topic, 'notes.md', b'Original content must not be lost when writing the prepared import transaction.', 'markdown')
    assert service.list_imports(topic) == []
