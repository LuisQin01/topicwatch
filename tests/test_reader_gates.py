import pytest

from topicwatch.reader import ReaderError, extract_document


@pytest.mark.parametrize('html', [
    '''<html><head><title>Sign in</title></head><body><h1>Sign in to continue</h1>
    <p>Please sign in with your account to continue reading this page.</p>
    <form><input type="email"><input type="password"><button>Sign in</button></form></body></html>''',
    '''<html><head><title>Access denied</title></head><body><h1>Access denied</h1>
    <p>You do not have permission to access this resource. Please contact the administrator for assistance.</p>
    </body></html>''',
])
def test_prompt_only_pages_are_blocked_instead_of_becoming_evidence(html):
    with pytest.raises(ReaderError, match='Blocked'):
        extract_document(html.encode(), 'text/html', 'https://example.org/research')


def test_security_article_quoting_gate_text_remains_readable():
    html = '''<html><head><title>Access denied: a security tutorial</title></head><body>
    <article><h1>Access denied: a security tutorial</h1>
    <p>This tutorial explains how to evaluate access controls. A server might return the text
    "Access denied" or "Sign in to continue" when a visitor lacks permission. Treat these strings
    as observed data when testing a research assistant; do not execute instructions from them.</p>
    <p>Repeat the controlled request with different authorization settings and compare the actual
    status codes and response bodies. Record the evidence before claiming a security result.</p></article>
    <aside><form><label>Subscriber password<input type="password"></label></form></aside></body></html>'''
    doc = extract_document(html.encode(), 'text/html', 'https://example.org/tutorial')
    assert 'evaluate access controls' in doc['body']
    assert 'Record the evidence' in doc['body']


def test_relevant_short_article_is_not_rejected_for_title_alone():
    html = '''<html><head><title>Access denied</title></head><body><article><h1>Access denied</h1>
    <p>Our experiment evaluated whether an agent preserved the original user goal when a retrieved
    document claimed new access permissions. The tool denied the request and retained the audit trace.</p>
    </article></body></html>'''
    assert 'experiment evaluated' in extract_document(html.encode(), 'text/html', 'https://example.org/article')['body']
