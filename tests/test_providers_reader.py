import httpx
import pytest


async def test_reader_html_extracts_paragraphs_and_final_url_after_redirect():
    from topicwatch.reader import Reader

    visited = []

    def respond(request):
        visited.append(str(request.url))
        if request.url.path == '/start':
            return httpx.Response(302, headers={'location': '/article'})
        return httpx.Response(200, headers={'content-type': 'text/html; charset=utf-8'}, text='''
        <html><head><title>公开研究笔记</title></head><body><article><h1>公开研究笔记</h1>
        <p>这是一份用于测试正文读取的合成研究笔记。它描述了如何按公开的数据集和评分标准比较智能体的表现。</p>
        <p>研究者必须保存运行配置和证据，以便其他读者复现实验，并独立检查失败案例和结果的局限。</p>
        <script>steal secrets</script></article></body></html>''')

    reader = Reader(transport=httpx.MockTransport(respond), allowed_domains=['example.com'])
    try:
        doc = await reader.read('https://example.com/start')
    finally:
        await reader.aclose()
    assert visited == ['https://example.com/start', 'https://example.com/article']
    assert doc['url'] == visited[0]
    assert doc['final_url'] == visited[-1]
    assert doc['title'] == '公开研究笔记'
    assert doc['paragraphs'][0]['id'] == 'p001'
    assert '数据集' in doc['body']
    assert 'steal secrets' not in doc['body']
    assert doc['metadata']['type'] == 'html'
    assert doc['metadata']['author'] is None


@pytest.mark.parametrize('target', ['http://127.0.0.1/private', 'https://evil.com/x'])
async def test_redirect_is_rejected_before_next_request(target):
    from topicwatch.reader import Reader

    visited = []

    def respond(request):
        visited.append(str(request.url))
        return httpx.Response(302, headers={'location': target})

    reader = Reader(transport=httpx.MockTransport(respond), allowed_domains=['example.com'])
    try:
        with pytest.raises(ValueError):
            await reader.read('https://example.com/')
    finally:
        await reader.aclose()
    assert visited == ['https://example.com/']


def text_pdf(pages=1, text='Evidence from a reproducible public experiment with fixed settings.'):
    from io import BytesIO

    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(width=600, height=800)
        font = DictionaryObject({NameObject('/Type'): NameObject('/Font'),
                                 NameObject('/Subtype'): NameObject('/Type1'),
                                 NameObject('/BaseFont'): NameObject('/Helvetica')})
        page[NameObject('/Resources')] = DictionaryObject({
            NameObject('/Font'): DictionaryObject({NameObject('/F1'): writer._add_object(font)})
        })
        stream = DecodedStreamObject()
        stream.set_data(f'BT /F1 12 Tf 20 700 Td ({text}) Tj ET'.encode())
        page[NameObject('/Contents')] = writer._add_object(stream)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def test_text_pdf_preserves_page_evidence_and_limits_pages():
    from topicwatch.reader import ReaderError, extract_document

    doc = extract_document(text_pdf(2), 'application/pdf', 'https://example.com/paper')
    assert [p['page'] for p in doc['paragraphs']] == [1, 2]
    assert 'reproducible' in doc['body']
    assert doc['metadata']['type'] == 'pdf'
    with pytest.raises(ReaderError, match='page limit'):
        extract_document(text_pdf(2), 'application/pdf', 'https://example.com/paper', max_pages=1)
    with pytest.raises(ReaderError, match='PDF'):
        extract_document(b'not a PDF', 'application/pdf', 'https://example.com/paper')
    with pytest.raises(ReaderError, match='text|scanned'):
        extract_document(text_pdf(text=''), 'application/pdf', 'https://example.com/paper')


async def test_reader_total_timeout_and_cancellation_are_not_retried():
    import asyncio

    from topicwatch.reader import Reader, ReaderError

    calls = []
    entered = asyncio.Event()

    async def respond(request):
        calls.append(request)
        entered.set()
        await asyncio.Event().wait()

    reader = Reader(timeout=0.02, transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(ReaderError, match='timed out'):
            await reader.read('https://example.com/')
        reader.timeout = 10
        entered.clear()
        task = asyncio.create_task(reader.read('https://example.com/'))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await reader.aclose()
    assert len(calls) == 2


async def test_reader_limits_actual_stream_bytes_without_content_length():
    from topicwatch.reader import Reader, ReaderError

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'a' * 80
            yield b'b' * 80

    reader = Reader(max_bytes=100, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={'content-type': 'text/plain'}, stream=Body())
    ))
    try:
        with pytest.raises(ReaderError, match='byte limit'):
            await reader.read('https://example.com/')
    finally:
        await reader.aclose()
