import httpx
import pytest

from topicwatch.config import Settings
from topicwatch.providers.live import LiveProvider
from topicwatch.security.proxy import PublicProxyTransport


async def test_explicit_project_proxy_reaches_api_and_reader(monkeypatch, tmp_path):
    from topicwatch import config

    monkeypatch.setattr(config, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setenv('TOPICWATCH_PROXY_URL', 'http://127.0.0.1:7897')
    monkeypatch.setenv('LLM_MODEL', 'test')
    monkeypatch.setenv('LLM_API_KEY', 'synthetic-model')
    monkeypatch.setenv('SEARCH_API_KEY', 'synthetic-search')
    settings = Settings.from_env()
    assert getattr(settings, 'proxy_url', '') == 'http://127.0.0.1:7897'
    requests = []

    async def handle(self, request):
        requests.append((self._proxy_url, request.url.host))
        if request.method == 'POST':
            return httpx.Response(200, json={'results': []})
        return httpx.Response(200, headers={'content-type': 'text/plain'},
                              text='Public research methods and reproducible evaluation. ' * 20)

    monkeypatch.setattr(PublicProxyTransport, 'handle_async_request', handle)
    provider = LiveProvider(settings)
    try:
        assert await provider.search('research', 1, []) == []
        document = await provider.read('https://example.org/paper')
        assert document['paragraphs']
    finally:
        await provider.aclose()
    assert requests == [('http://127.0.0.1:7897', 'api.tavily.com'),
                        ('http://127.0.0.1:7897', 'example.org')]


@pytest.mark.parametrize('value', ['http://example.org:7897', 'http://127.0.0.1:0',
                                   'http://user:password@127.0.0.1:7897',
                                   'http://127.0.0.1:7897/path', 'https://127.0.0.1:7897'])
def test_invalid_proxy_configuration_is_rejected_without_value_echo(value):
    from topicwatch.config import ConfigurationError

    with pytest.raises(ConfigurationError, match='TOPICWATCH_PROXY_URL') as exc:
        Settings(proxy_url=value)
    assert value not in str(exc.value)


def test_standard_environment_proxies_are_not_inherited(monkeypatch, tmp_path):
    from topicwatch import config

    monkeypatch.setattr(config, 'PROJECT_ROOT', tmp_path)
    monkeypatch.delenv('TOPICWATCH_PROXY_URL', raising=False)
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:9999')
    assert Settings.from_env().proxy_url == ''
