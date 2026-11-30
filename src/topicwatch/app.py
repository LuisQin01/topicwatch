"""Local HTTP interface. Runtime owns execution; Store owns persisted truth."""
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException


def error_response(status, code, message, detail=None):
    return JSONResponse(status_code=status, content={'error': {
        'code': code, 'message': message, 'retriable': False, 'detail': detail or {}}})


class ActionInput(BaseModel):
    model_config = ConfigDict(extra='forbid')


class TopicInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(min_length=10, max_length=2000)
    language_preference: Literal['any', 'zh', 'en'] = 'any'
    allowed_domains: list[str] = Field(default_factory=list, max_length=100)
    max_new_items: int = Field(default=5, ge=1, le=10, strict=True)


class TopicPatch(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    title: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, min_length=10, max_length=2000)
    language_preference: Literal['any', 'zh', 'en'] | None = None
    allowed_domains: list[str] | None = None
    max_new_items: int | None = Field(default=None, ge=1, le=10, strict=True)


def create_app(settings=None, store=None, runtime=None) -> FastAPI:
    if settings is None:
        from .config import Settings
        settings = Settings.from_env()
    if store is None:
        from .store import Store
        store = Store(settings.data_dir)
    if runtime is None:
        from .runtime import Runtime
        runtime = Runtime(store, settings)

    @asynccontextmanager
    async def lifespan(app):
        await runtime.start()
        try:
            if automation:
                await automation.start()
            yield
        finally:
            try:
                if automation:
                    await automation.close()
            finally:
                await runtime.close()

    app = FastAPI(title='TopicWatch', lifespan=lifespan)
    app.state.store = store
    app.state.runtime = runtime
    app.state.settings = settings
    host = getattr(settings, 'host', '127.0.0.1')
    port = int(getattr(settings, 'port', 8765))
    if host not in {'127.0.0.1', 'localhost', '::1'}:
        raise ValueError('Web server host must be a loopback address')
    hosts = {host, 'localhost'}
    authorities = {f'{"[" + h + "]" if ":" in h else h}:{port}' for h in hosts}
    if port == 80:
        authorities |= hosts
    origins = {'http://' + authority for authority in authorities}

    @app.middleware('http')
    async def local_requests(request: Request, call_next):
        if len(request.headers.getlist('host')) != 1 or request.headers.get('host', '').lower() not in authorities:
            return error_response(403, 'forbidden_host', '仅允许配置的本机地址与端口')
        if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
            origin_values = request.headers.getlist('origin')
            if (len(origin_values) > 1 or (origin_values and origin_values[0] not in origins)
                    or request.headers.get('sec-fetch-site') == 'cross-site'):
                return error_response(403, 'forbidden_origin', '不允许跨站写入请求')
            if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
                return error_response(415, 'unsupported_media_type', '写入请求必须使用 application/json')
        response = await call_next(request)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "img-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.get('/health')
    def health():
        return {'status': 'ok', 'mode': settings.mode}

    @app.post('/api/topics', status_code=201)
    def create_topic(payload: TopicInput):
        return store.create_topic(payload.model_dump())

    @app.get('/api/topics')
    def topics(limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
        items = store.list_topics()[offset:offset + limit + 1]
        return {'items': items[:limit], 'has_more': len(items) > limit}

    @app.get('/api/topics/{topic_id}')
    def topic(topic_id: str):
        return dict(store.get_topic(topic_id), recent_runs=store.list_runs(topic_id)[:10])

    @app.patch('/api/topics/{topic_id}')
    def edit_topic(topic_id: str, payload: TopicPatch):
        fields = payload.model_dump(exclude_unset=True)
        current = store.get_topic(topic_id)
        TopicInput.model_validate({key: current[key] for key in TopicInput.model_fields if key in current} | fields)
        return store.update_topic(topic_id, fields)

    @app.exception_handler(KeyError)
    async def missing(request, exc):
        return error_response(404, 'not_found', '未找到请求的记录')

    @app.exception_handler(ValueError)
    @app.exception_handler(ValidationError)
    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return error_response(422, 'validation_error', '输入不符合要求，请检查字段格式和范围')

    @app.exception_handler(RuntimeError)
    async def conflict(request, exc):
        return error_response(409, 'conflict', '当前运行状态不允许此操作')

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return error_response(exc.status_code, 'not_found' if exc.status_code == 404 else 'http_error',
                              '未找到请求的资源' if exc.status_code == 404 else '请求无法处理')

    @app.post('/api/topics/{topic_id}/runs', status_code=201)
    async def enqueue(topic_id: str, payload: Annotated[ActionInput | None, Body()] = None,
                      idempotency_key: str | None = Header(default=None, max_length=200)):
        store.get_topic(topic_id)
        try:
            return await runtime.enqueue(topic_id, idempotency_key=idempotency_key)
        except RuntimeError:
            active = next((r for r in store.list_runs(topic_id)
                           if r['status'] in ('queued', 'running', 'stopping', 'interrupted')), None)
            return error_response(409, 'conflict', '此主题已有活动运行',
                                  {'run_id': active['id']} if active else {})

    @app.get('/api/runs/{run_id}')
    def run(run_id: str):
        return store.get_run(run_id)

    @app.get('/api/runs/{run_id}/events')
    def events(run_id: str, after_seq: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100)):
        store.get_run(run_id)
        rows = store.list_events(run_id, after_seq=after_seq, limit=limit + 1)
        items = rows[:limit]
        return {'items': items, 'has_more': len(rows) > limit,
                'next_seq': items[-1]['seq'] if items else after_seq}

    @app.post('/api/runs/{run_id}/cancel')
    async def cancel(run_id: str, payload: Annotated[ActionInput | None, Body()] = None):
        store.get_run(run_id)
        return await runtime.cancel(run_id)

    @app.post('/api/runs/{run_id}/resume')
    async def resume(run_id: str, payload: Annotated[ActionInput | None, Body()] = None):
        store.get_run(run_id)
        return await runtime.resume(run_id)

    @app.get('/api/topics/{topic_id}/documents')
    def documents(topic_id: str, query: str = Query('', max_length=2000), limit: int = Query(50, ge=1, le=100),
                  offset: int = Query(0, ge=0)):
        store.get_topic(topic_id)
        if query and hasattr(app.state, 'library_tools'):
            return app.state.library_tools.search(topic_id, query, limit=limit, offset=offset)
        rows = store.list_documents(topic_id, query=query)[offset:offset + limit + 1]
        return {'items': rows[:limit], 'has_more': len(rows) > limit}

    @app.get('/api/documents/{document_id}')
    def document(document_id: str, topic_id: str):
        return store.get_document(document_id, topic_id)

    @app.get('/api/runs/{run_id}/brief')
    def brief(run_id: str, download: bool = False):
        current = store.get_run(run_id)
        text = store.get_brief(run_id)
        partial = current['status'] not in ('completed', 'completed_with_warnings')
        if download:
            return PlainTextResponse(text, media_type='text/markdown', headers={
                'Content-Disposition': 'attachment; filename="brief.md"',
                'X-TopicWatch-Partial': str(partial).lower()})
        return {'text': text, 'partial': partial, 'mode': current['mode']}

    @app.get('/api/runs/{run_id}/results')
    def results(run_id: str):
        store.get_run(run_id)
        return store.get_results(run_id)

    assets = Path(__file__).parent
    templates = Jinja2Templates(directory=str(assets / 'templates'))
    status_labels = {'queued': '排队中', 'running': '运行中', 'stopping': '正在停止',
                     'cancelled': '已停止', 'interrupted': '已中断', 'completed': '已完成',
                     'completed_with_warnings': '完成（有警告）', 'failed': '失败'}
    phase_labels = {'planning': '规划', 'searching': '搜索', 'reading': '读取正文',
                    'evaluating': '筛选与证据核对', 'archiving': '归档', 'finalizing': '生成简报'}
    metric_labels = {'new': '新增', 'updated': '更新', 'duplicate': '重复', 'excluded': '排除',
                     'failed': '失败', 'needs_review': '待确认', 'pending': '未完成'}
    for name, labels in [('status_label', status_labels), ('phase_label', phase_labels),
                         ('metric_label', metric_labels)]:
        templates.env.filters[name] = lambda value, labels=labels: labels.get(value, value)
    app.mount('/static', StaticFiles(directory=str(assets / 'static')), name='static')

    def render(request, name, **context):
        return templates.TemplateResponse(request=request, name=name,
                                          context={'mode': settings.mode, **context})

    def safe_source(value):
        if not isinstance(value, str) or any(ord(c) < 32 for c in value):
            return None
        try:
            parsed = urlsplit(value)
            if parsed.hostname == 'imports.topicwatch.invalid':
                return None
            if parsed.scheme in {'http', 'https'} and parsed.hostname and not parsed.username and not parsed.password:
                return value
        except ValueError:
            pass
        return None

    @app.get('/')
    def home(request: Request):
        return render(request, 'index.html', topics=store.list_topics())

    @app.get('/topics/{topic_id}')
    def topic_page(request: Request, topic_id: str):
        return render(request, 'topic.html', topic=store.get_topic(topic_id), runs=store.list_runs(topic_id))

    @app.get('/runs/{run_id}')
    def run_page(request: Request, run_id: str):
        return render(request, 'run.html', run=store.get_run(run_id))

    @app.get('/topics/{topic_id}/documents')
    def library_page(request: Request, topic_id: str, query: str = Query('', max_length=2000), offset: int = Query(0, ge=0)):
        topic = store.get_topic(topic_id)
        if query and hasattr(app.state, 'library_tools'):
            result = app.state.library_tools.search(topic_id, query, limit=20, offset=offset)
            return render(request, 'library.html', topic=topic, documents=result['items'], query=query,
                          offset=offset, previous=max(0, offset - 20), next_offset=offset + 20,
                          has_more=result['has_more'], unavailable=result['unavailable_document_ids'])
        rows = store.list_documents(topic_id, query=query)[offset:offset + 21]
        return render(request, 'library.html', topic=topic, documents=rows[:20], query=query,
                      offset=offset, previous=max(0, offset - 20), next_offset=offset + 20, has_more=len(rows) > 20)

    @app.get('/documents/{document_id}')
    def document_page(request: Request, document_id: str, topic_id: str):
        doc = store.get_document(document_id, topic_id)
        return render(request, 'document.html', doc=doc, topic_id=topic_id, note=doc.get('note', {}),
                      source_url=safe_source(doc.get('canonical_url') or doc.get('url')),
                      final_url=safe_source(doc.get('final_url')))

    automation = None
    # P1 features require the persistent Store; lightweight core-only adapters
    # can still use the original HTTP contract without SQLite-specific services.
    if hasattr(store, 'connection'):
        from .p1_web import install

        automation = install(app, store, runtime, settings, render)
    return app
