from copy import deepcopy
from types import SimpleNamespace

import pytest


def settings(mode='fixture'):
    return SimpleNamespace(mode=mode, llm_base_url='https://api.openai.com/v1',
                           llm_model='', llm_api_key='', search_api_key='')


async def run_fixture(provider, library):
    context = {'topic': {'title': 'AI Agent 评测', 'description': '关注可复现的评测方法与证据。',
                         'allowed_domains': [], 'max_new_items': 5},
               'candidates': [], 'library': library, 'budget': {}, 'mode': 'fixture'}
    actions = []
    proposals = []
    for _ in range(30):
        action = await provider.action(deepcopy(context))
        actions.append(action['tool'])
        args = action['arguments']
        if action['tool'] == 'search_sources':
            hits = await provider.search(args['query'], args['limit'], [])
            context['candidates'] = [dict(hit, id=str(n), read_status='pending', document=None,
                                          outcome=None, reason='') for n, hit in enumerate(hits)]
        elif action['tool'] == 'read_source':
            candidate = next(c for c in context['candidates'] if c['id'] == args['candidate_id'])
            try:
                candidate['document'] = await provider.read(candidate['url'])
                candidate['read_status'] = 'read'
            except ValueError:
                candidate.update(read_status='failed', outcome='failed')
        elif action['tool'] == 'propose_note':
            candidate = next(c for c in context['candidates'] if c['id'] == args['candidate_id'])
            candidate['outcome'] = 'excluded' if args['decision'] == 'exclude' else 'new'
            proposals.append((candidate, args))
        elif action['tool'] == 'finish_run':
            return actions, proposals, context['candidates']
        else:
            pytest.fail('Unexpected fixture action')
    pytest.fail('Fixture loop did not terminate')


async def test_fixture_is_finite_evidence_bound_and_rereads_for_incremental_runs():
    from topicwatch.providers import create_provider

    provider = create_provider(settings())
    try:
        first = await run_fixture(provider, [])
        second = await run_fixture(provider, [{'url': 'https://fixture.example/methods'}])
        assert first == second
        actions, proposals, candidates = first
        assert actions[-1] == 'finish_run'
        assert actions.count('search_sources') == 1
        assert len(candidates) >= 5
        assert any(c['outcome'] == 'failed' for c in candidates)
        assert any(a['decision'] == 'exclude' for _, a in proposals)
        included = [(c, a) for c, a in proposals if a['decision'] == 'include']
        bodies = [c['document']['body'] for c, _ in included]
        assert len(set(bodies)) >= 2
        assert len(set(bodies)) < len(bodies)
        for candidate, args in included:
            note = args['note']
            assert note['summary'] and note['key_points'] and note['limitations']
            for evidence in note['evidence']:
                p = next(p for p in candidate['document']['paragraphs'] if p['id'] == evidence['paragraph_id'])
                assert evidence['quote'] in p['text']
    finally:
        await provider.aclose()


async def test_fixture_domain_scope_does_not_silently_return_other_domains():
    from topicwatch.providers import create_provider

    provider = create_provider(settings())
    assert await provider.search('topic', 5, ['example.org']) == []
    await provider.aclose()


def test_live_factory_rejects_missing_keys_instead_of_falling_back():
    from topicwatch.providers import create_provider

    with pytest.raises(ValueError, match='Missing live configuration'):
        create_provider(settings('live'))
