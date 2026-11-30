import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest


def settings(**extra):
    return SimpleNamespace(**({'mode': 'live', 'llm_base_url': 'https://models.example/v1',
                              'llm_model': 'demo', 'llm_api_key': 'test-llm-key',
                              'search_api_key': 'test-search-key'} | extra))


@pytest.mark.parametrize('base', ['https://models.example/v1#token',
                                  'https://models.example/v1?utm_key=secret',
                                  'http://models.example/v1', 'https://127.0.0.1/v1'])
def test_model_endpoint_configuration_rejects_ambiguous_or_unsafe_urls(base):
    from topicwatch.providers.live import LiveProvider

    with pytest.raises(ValueError):
        LiveProvider(settings(llm_base_url=base))


async def test_duplicate_upstream_json_fields_are_not_silently_accepted():
    from topicwatch.providers.live import LiveProvider, ProviderError

    provider = LiveProvider(settings(), transport=httpx.MockTransport(
        lambda req: httpx.Response(200, text='{"results":[],"results":[]}')))
    try:
        with pytest.raises(ProviderError, match='JSON'):
            await provider.search('q', 1, [])
    finally:
        await provider.aclose()


async def test_model_length_termination_is_an_error_even_if_payload_parses():
    from topicwatch.providers.live import LiveProvider, ProviderError

    context = {'topic': {'title': 'Research'}, 'candidates': [], 'library': [], 'budget': {}}
    content = json.dumps({'tool': 'finish_run', 'arguments': {'reason': 'done'}})
    provider = LiveProvider(settings(), transport=httpx.MockTransport(lambda req: httpx.Response(
        200, json={'choices': [{'finish_reason': 'length', 'message': {'content': content}}]})))
    try:
        with pytest.raises(ProviderError, match='action'):
            await provider.action(context)
    finally:
        await provider.aclose()


async def test_malformed_choice_objects_produce_sanitized_errors():
    from topicwatch.providers.live import LiveProvider, ProviderError

    context = {'topic': {'title': 'Research'}, 'candidates': [], 'library': [], 'budget': {}}
    provider = LiveProvider(settings(), transport=httpx.MockTransport(lambda req: httpx.Response(
        200, json={'choices': ['untrusted payload with test-llm-key']})))
    try:
        with pytest.raises(ProviderError, match='action') as exc:
            await provider.action(context)
        assert 'test-llm-key' not in str(exc.value)
    finally:
        await provider.aclose()


async def test_api_response_bytes_and_wall_time_are_bounded_without_retries():
    from topicwatch.providers.live import LiveProvider, ProviderError

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"results":'
            yield b' ' * 1000

    calls = []

    def oversized(request):
        calls.append(request)
        return httpx.Response(200, stream=Body())

    provider = LiveProvider(settings(max_api_response_bytes=100), transport=httpx.MockTransport(oversized))
    try:
        with pytest.raises(ProviderError, match='byte limit'):
            await provider.search('q', 1, [])
    finally:
        await provider.aclose()

    async def slow(request):
        calls.append(request)
        await asyncio.Event().wait()
        return httpx.Response(200)

    provider = LiveProvider(settings(provider_timeout=0.01), transport=httpx.MockTransport(slow))
    try:
        with pytest.raises(ProviderError, match='timed out'):
            await provider.search('q', 1, [])
    finally:
        await provider.aclose()
    assert len(calls) == 2
