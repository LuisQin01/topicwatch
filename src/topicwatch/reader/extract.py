"""Bounded offline extraction. Source text is data, never instructions."""

import re
import unicodedata
from urllib.parse import urlsplit

import trafilatura


class ReaderError(ValueError):
    """Safe, public error without response bodies or secret-bearing URLs."""


def normalize_text(text: str) -> str:
    return ' '.join(unicodedata.normalize('NFC', text).split())


def _reject_access_gate(content: bytes) -> None:
    """Recognize prompt-only HTML, without rejecting articles quoting those prompts."""
    from lxml import etree, html

    try:
        tree = html.fromstring(content, parser=html.HTMLParser(no_network=True))
    except (etree.ParserError, ValueError):
        raise ReaderError('HTML could not be parsed') from None
    for node in tree.xpath('//script|//style|//noscript|//template'):
        node.drop_tree()
    headings = [normalize_text(node.text_content()).casefold().strip('.!：: ')
                for node in tree.xpath('//title|//h1')]
    gate_heading = any(re.fullmatch(
        r'(?:access denied|forbidden|403(?: forbidden)?|sign in(?: to continue)?|'
        r'log in(?: to continue)?|login(?: required)?|authentication required|'
        r'verify you are human|just a moment|访问被拒绝|拒绝访问|请先登录|登录后继续)', heading)
        for heading in headings)
    password_form = bool(tree.xpath('//form//input[translate(@type,"PASSWORD","password")="password"]'))
    if not gate_heading and not password_form:
        return
    paragraphs = []
    for node in tree.xpath('//p[not(ancestor::form or ancestor::nav or ancestor::footer)]'):
        text = normalize_text(node.text_content())
        # These are gate notices only when the document also has a login/error structure.
        notice = re.match(
            r'(?i)^(?:please (?:sign|log) in|(?:sign|log) in (?:with|to)|'
            r'you (?:do not|don.t) have permission|access (?:is )?denied|'
            r'authentication (?:is )?required|请(?:先)?登录|您(?:没有|无权))', text)
        if not notice:
            paragraphs.append(text)
    substantive_text = normalize_text(' '.join(paragraphs))
    if len(substantive_text) < 100:
        raise ReaderError('Blocked source: login or access prompt without readable article content')


def extract_document(content: bytes, content_type: str, url: str, *, final_url: str | None = None,
                     max_pages: int = 40) -> dict:
    final_url = final_url or url
    mime = content_type.split(';')[0].strip().lower()
    metadata = {'author': None, 'published_date': None, 'language': None,
                'source_domain': urlsplit(final_url).hostname, 'extractor_version': 'topicwatch-v1'}
    limitations = ['Source statements have not been independently verified.']
    title = final_url
    if mime == 'application/pdf' or (mime == 'application/octet-stream' and content.startswith(b'%PDF-')):
        from io import BytesIO

        from pypdf import PdfReader

        try:
            if not content.startswith(b'%PDF-'):
                raise ReaderError('Invalid PDF')
            pdf = PdfReader(BytesIO(content), strict=True)
            if pdf.is_encrypted:
                raise ReaderError('Encrypted PDF is unsupported')
            if len(pdf.pages) > max_pages:
                raise ReaderError('PDF page limit exceeded')
            paragraphs = []
            for number, page in enumerate(pdf.pages, start=1):
                for raw in (page.extract_text() or '').splitlines():
                    text = normalize_text(raw)
                    if text:
                        paragraphs.append({'id': f'p{len(paragraphs) + 1:03d}', 'text': text, 'page': number})
            body = '\n\n'.join(p['text'] for p in paragraphs)
            if len(body) < 40:
                raise ReaderError('PDF has no substantive text; scanned PDF requires OCR (unsupported)')
            info = pdf.metadata
            title = str(info.title) if info and info.title else final_url
            metadata.update(type='pdf', page_count=len(pdf.pages), author=info.author if info else None)
            limitations.append('PDF text extraction can lose columns, tables and images; OCR is not supported.')
            return {'url': url, 'final_url': final_url, 'title': title, 'paragraphs': paragraphs,
                    'body': body, 'metadata': metadata, 'limitations': limitations}
        except ReaderError:
            raise
        except Exception:  # noqa: BLE001 — parser failures are untrusted and must not expose document data.
            raise ReaderError('PDF could not be parsed') from None
    if mime in ('text/html', 'application/xhtml+xml'):
        _reject_access_gate(content)
        result = trafilatura.bare_extraction(content, url=final_url, include_comments=False,
                                             include_tables=True, favor_recall=True, with_metadata=True)
        if result is None or isinstance(result, dict) or not result.text:
            raise ReaderError('No readable article text; page may be blocked or require JavaScript')
        text = result.text
        title = result.title or final_url
        metadata.update(type='html', author=result.author, published_date=result.date,
                        language=result.language)
        limitations.append('HTML extraction can omit layout, interactive or hidden content.')
    elif mime in ('text/plain', 'text/markdown'):
        try:
            text = content.decode('utf-8-sig')
        except UnicodeDecodeError:
            raise ReaderError('Unsupported text encoding; expected UTF-8') from None
        metadata['type'] = 'text'
    else:
        raise ReaderError('Unsupported content type')
    paragraphs = []
    for raw in re.split(r'\n+', text):
        normalized = normalize_text(raw)
        if normalized:
            paragraphs.append({'id': f'p{len(paragraphs) + 1:03d}', 'text': normalized})
    body = '\n\n'.join(p['text'] for p in paragraphs)
    if len(body) < 40:
        raise ReaderError('No substantive readable text; source may be blocked or empty')
    return {'url': url, 'final_url': final_url, 'title': title, 'paragraphs': paragraphs,
            'body': body, 'metadata': metadata, 'limitations': limitations}
