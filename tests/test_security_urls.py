import pytest


def test_canonical_identity_preserves_business_query_and_path():
    from topicwatch.security.urls import canonicalize_url

    assert canonicalize_url('HTTPS://Example.COM:443/a%2Fb?x=1&x=2&utm_source=mail&flag#top') == (
        'https://example.com/a%2Fb?x=1&x=2&flag'
    )
    assert canonicalize_url('https://EXAMPLE.com') == 'https://example.com/'
    assert canonicalize_url('https://www.example.com/A?sort=desc') != canonicalize_url(
        'https://example.com/a?sort=asc'
    )


@pytest.mark.parametrize('url', [
    'file:///etc/passwd', 'http://user:pass@example.com/', 'http://localhost/',
    'http://127.0.0.1/', 'http://169.254.169.254/', 'http://168.63.129.16/', 'http://10.1.2.3/',
    'http://[::1]/', 'http://[::ffff:127.0.0.1]/', 'http://[fec0::1]/', 'http://224.0.0.1/',
    'http://0.0.0.0/', 'http://100.64.0.1/', 'http://example.com\\@evil.com/',
    'http://example.com/\nfoo', 'http://example.com:99999/',
])
def test_reject_unsafe_urls(url):
    from topicwatch.security.urls import validate_public_url

    with pytest.raises(ValueError):
        validate_public_url(url)


def test_allowed_domains_exact_and_idna_normalized():
    from topicwatch.security.urls import validate_public_url

    assert validate_public_url('https://EXAMPLE.com./x', ['example.com']) == 'https://example.com/x'
    assert validate_public_url('https://例子.com/', ['例子.com']) == 'https://xn--fsqu00a.com/'
    for host in ['sub.example.com', 'example.com.evil.com', 'badexample.com']:
        with pytest.raises(ValueError):
            validate_public_url('https://' + host, ['example.com'])
