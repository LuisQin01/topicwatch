"""P1 HTTP endpoints, sharing the application's origin policy and Runtime."""
import base64
import binascii
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import Body, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .automation import Automation
from .imports import ImportService
from .library_tools import LibraryTools
from .providers.protocol import redact, strict_json
from .providers.sources import get_source_config, set_source_config
from .quality import QualityService


class EmptyInput(BaseModel):
    model_config = ConfigDict(extra='forbid')


class ReminderInput(EmptyInput):
    title: str = Field(min_length=1, max_length=200)
    due_at: str = Field(max_length=64)


class UploadInput(EmptyInput):
    filename: str = Field(min_length=1, max_length=255)
    kind: Literal['markdown', 'pdf', 'reading_list']
    content_base64: str = Field(max_length=14 * 1024 * 1024)


def _preview(item):
    return {**{key: value for key, value in item.items() if key not in {'paragraphs', 'candidates'}},
            'candidates': [{k: v for k, v in candidate.items() if k != 'document'}
                           for candidate in item['candidates']],
            'paragraph_count': len(item['paragraphs']),
            'paragraphs': [{**p, 'text': p['text'][:2000]} for p in item['paragraphs'][:8]],
            'preview_truncated': len(item['paragraphs']) > 8 or any(len(p['text']) > 2000 for p in item['paragraphs'])}


def install(app, store, runtime, settings, render):
    imports = ImportService(store, settings)
    library = LibraryTools(store, settings)
    quality = QualityService(store, settings)
    automation = Automation(store, runtime, settings, check_links=quality.check_links)
    app.state.automation = automation
    app.state.imports = imports
    app.state.library_tools = library
    app.state.quality = quality
    root = '/api/topics/{topic_id}'

    @app.get('/topics/{topic_id}/workspace')
    def workspace(request: Request, topic_id: str):
        return render(request, 'workspace.html', topic=store.get_topic(topic_id),
                      documents=store.list_documents(topic_id))

    @app.get(root + '/schedule')
    def schedule(topic_id: str):
        return automation.get_schedule(topic_id)

    @app.put(root + '/schedule')
    def save_schedule(topic_id: str, payload: Annotated[dict, Body()]):
        return automation.set_schedule(topic_id, payload)

    @app.get(root + '/reminders')
    def reminders(topic_id: str):
        return {'items': automation.list_reminders(topic_id)}

    @app.post(root + '/reminders', status_code=201)
    def add_reminder(topic_id: str, payload: ReminderInput):
        return automation.add_reminder(topic_id, redact(payload.model_dump(),
                                       (settings.llm_api_key, settings.search_api_key)))

    @app.post(root + '/reminders/{reminder_id}/ack')
    def acknowledge(topic_id: str, reminder_id: str, payload: EmptyInput):
        return automation.acknowledge(topic_id, reminder_id)

    @app.get(root + '/sources')
    def sources(topic_id: str):
        return get_source_config(store, topic_id)

    @app.put(root + '/sources')
    def save_sources(topic_id: str, payload: Annotated[dict, Body()]):
        # Never save configured provider secrets in a feed URL or echoed settings.
        cleaned = redact(payload, (settings.llm_api_key, settings.search_api_key))
        if cleaned != payload:
            raise ValueError('Source configuration contains a configured secret')
        return set_source_config(store, topic_id, payload)

    @app.get(root + '/imports')
    def list_imports(topic_id: str):
        return {'items': imports.list_imports(topic_id)}

    @app.get(root + '/imports/{import_id}')
    def get_import(topic_id: str, import_id: str):
        return _preview(imports.get_import(topic_id, import_id))

    @app.get(root + '/imports/{import_id}/original')
    def original_import(topic_id: str, import_id: str):
        filename, content = imports.get_original(topic_id, import_id)
        return Response(content, media_type='application/octet-stream', headers={
            'Content-Disposition': "attachment; filename*=UTF-8''" + quote(filename, safe=''),
        })

    @app.post(root + '/imports', status_code=201)
    async def prepare_import(topic_id: str, request: Request):
        store.get_topic(topic_id)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 14 * 1024 * 1024:
                raise HTTPException(413)
            body.extend(chunk)
        upload = UploadInput.model_validate(strict_json(bytes(body)))
        try:
            content = base64.b64decode(upload.content_base64, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError('Invalid upload encoding') from None
        prepared = await run_in_threadpool(imports.prepare, topic_id, upload.filename, content, upload.kind)
        return _preview(prepared)

    @app.post(root + '/imports/{import_id}/submit', status_code=201)
    async def submit_import(topic_id: str, import_id: str, payload: EmptyInput):
        return await imports.submit(topic_id, import_id, runtime)

    @app.get(root + '/search')
    def search(topic_id: str, query: str = Query('', max_length=2000),
               limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
        return library.search(topic_id, query, limit=limit, offset=offset)

    @app.post(root + '/similar')
    def similar(topic_id: str, payload: EmptyInput):
        titles = {d['id']: d['title'] for d in store.list_documents(topic_id)}
        return {'items': [{**pair, 'left_title': titles[pair['left_id']], 'right_title': titles[pair['right_id']]}
                          for pair in library.near_duplicates(topic_id)]}

    @app.get(root + '/clusters')
    def clusters(topic_id: str):
        return library.get_clusters(topic_id)

    @app.post(root + '/clusters')
    async def cluster(topic_id: str, payload: EmptyInput):
        return await library.cluster(topic_id)

    @app.delete(root + '/clusters')
    def clear_clusters(topic_id: str, payload: EmptyInput):
        return library.clear_clusters(topic_id)

    @app.post(root + '/link-checks')
    async def check_links(topic_id: str, payload: EmptyInput):
        return await quality.check_links(topic_id)

    @app.get(root + '/link-checks')
    def link_history(topic_id: str):
        return {'items': quality.history(topic_id)}

    @app.get(root + '/documents/{document_id}/quality')
    def get_quality(topic_id: str, document_id: str):
        return quality.describe(topic_id, document_id)

    @app.put(root + '/documents/{document_id}/quality')
    def annotate(topic_id: str, document_id: str, payload: Annotated[dict, Body()]):
        return quality.annotate(topic_id, document_id, payload)

    return automation
