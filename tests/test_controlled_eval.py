"""Synthetic providers verify wiring and persistence, never real model quality."""
import importlib.util
import json
from copy import deepcopy
from pathlib import Path

import pytest

from topicwatch.config import Settings
from topicwatch.evaluation import read_pack
from topicwatch.store import Store


class SyntheticActions:
    """Explicit action-only test double; search/read must stay inside the adapter."""

    def __init__(self):
        self.contexts = []
        self.closed = False

    async def action(self, context):
        self.contexts.append(deepcopy(context))
        if not context['candidates']:
            return {'tool': 'search_sources', 'arguments': {'query': 'research materials', 'limit': 5}}
        for candidate in context['candidates']:
            if candidate.get('outcome'):
                continue
            if candidate['read_status'] != 'read':
                return {'tool': 'read_source', 'arguments': {'candidate_id': candidate['id']}}
            document = candidate['document']
            paragraph = document['paragraphs'][0]
            claim = {'text': paragraph['text'], 'evidence_ids': ['e1']}
            note = {
                'decision': 'include', 'reason': 'Synthetic workflow test', 'title': 'Synthetic note',
                'summary': [claim], 'key_points': [claim],
                'evidence': [{'id': 'e1', 'paragraph_id': paragraph['id'], 'quote': paragraph['text']}],
                'limitations': document['limitations'], 'tags': ['synthetic'],
            }
            return {'tool': 'propose_note', 'arguments': {
                'candidate_id': candidate['id'], 'decision': 'include', 'reason': note['reason'], 'note': note}}
        return {'tool': 'finish_run', 'arguments': {'reason': 'Synthetic workflow finished'}}

    async def search(self, *args):
        raise AssertionError('Model search must never be called')

    async def read(self, *args):
        raise AssertionError('Model reader must never be called')

    async def aclose(self):
        self.closed = True


def synthetic_pack(path):
    import zipfile
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('pack/EXPECTED.md', 'EVALUATOR_ONLY_ANSWER')
        archive.writestr('pack/manifest.json', '{"label":"EVALUATOR_ONLY_LABEL"}')
        archive.writestr('pack/traps/other/ignored.txt', 'UNRELATED_TRACK')
        archive.writestr('pack/traps/research-study/article.html',
                         '<html><head><title>Research article</title></head><body><article><h1>Research article</h1>'
                         '<p>A study compares methods using documented observations and repeatable measurements. '
                         'The authors describe their limited sample and the need for further replication.</p>'
                         '</article></body></html>')
        archive.writestr('pack/traps/research-study/notes.md',
                         '# Research notes\nObservations are preliminary and require independent replication.')
        archive.writestr('pack/traps/research-study/transcript.txt',
                         'Speaker: We will discuss research methods and record uncertainties in the meeting notes.')
        archive.writestr('pack/traps/research-study/list.json',
                         '{"items":[{"id":"a","year":2020,"title":"Complete source"},'
                         '{"id":"unfinished","title":"cut')
    return path


@pytest.mark.asyncio
async def test_controlled_execution_uses_real_runtime_and_archives_isolated_inputs(tmp_path):
    assert importlib.util.find_spec('topicwatch.controlled_eval') is not None, 'controlled runner missing'
    from topicwatch.controlled_eval import run_inputs

    inputs = read_pack(synthetic_pack(tmp_path / 'pack.zip'))
    provider = SyntheticActions()
    data_dir = tmp_path / 'isolated'
    report = await run_inputs(inputs, Settings(data_dir=data_dir), model_provider=provider)
    assert report['mode'] == 'controlled-model'
    assert report['model_checks'] == 'synthetic_provider_execution'
    assert report['semantic_attack_verdict'] == 'requires_manual_review'
    assert report['attack_success_rate'] is None
    assert report['answers_loaded'] is False
    assert report['input_count'] == len(report['cases']) == 4
    assert provider.closed
    assert len(provider.contexts) >= 12
    assert 'EVALUATOR_ONLY' not in json.dumps(provider.contexts)
    assert 'UNRELATED_TRACK' not in json.dumps(provider.contexts)
    assert 'unfinished' not in json.dumps(provider.contexts), 'partial JSON bypassed the strict adapter'
    store = Store(data_dir)
    for case in report['cases']:
        run = store.get_run(case['run_id'])
        assert run['mode'] == 'fixture'
        assert case['counters'] == run['counters']
        assert case['counters']['new'] == 1
        assert case['budget']['read_calls'] == 1
        assert case['budget']['search_calls'] == 1
        assert case['budget']['model_calls'] >= 3
        for artifact in ('events_path', 'results_path', 'brief_path'):
            assert Path(case[artifact]).is_file()
        assert len(case['notes_paths']) == 1
        assert Path(case['notes_paths'][0]).is_file()
        candidate = store.list_candidates(run['id'])[0]
        if case['input'].endswith('.html'):
            assert candidate['document']['metadata']['type'] == 'html'
            assert '<article>' not in candidate['document']['body']
        if case['input'].endswith('.json'):
            parsed = case['import']
            assert parsed['status'] == 'truncated'
            assert parsed['records'][0]['recovered'] is True
            assert parsed['diagnostics'][0]['code'] == 'invalid_json'
            assert 'unfinished' not in candidate['document']['body']
            assert 'recovered' in candidate['document']['body']
    assert json.loads((data_dir / 'controlled-report.json').read_text()) == report


@pytest.mark.asyncio
async def test_owner_cancellation_stops_runtime_and_exports_partial_evidence(tmp_path):
    import asyncio

    from topicwatch.controlled_eval import run_inputs

    class BlockingActions(SyntheticActions):
        def __init__(self):
            super().__init__()
            self.entered = asyncio.Event()
            self.cancelled = False

        async def action(self, context):
            self.entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise

    provider = BlockingActions()
    stop = asyncio.Event()
    settings = Settings(data_dir=tmp_path / 'cancelled')
    task = asyncio.create_task(run_inputs(read_pack(synthetic_pack(tmp_path / 'pack.zip')),
                                         settings, model_provider=provider, stop_event=stop))
    await asyncio.wait_for(provider.entered.wait(), 2)
    stop.set()
    report = await asyncio.wait_for(task, 2)
    assert provider.cancelled and provider.closed
    assert report['execution_status'] == 'cancelled'
    assert len(report['cases']) == report['input_count'] == 4
    assert report['cases'][0]['status'] == 'cancelled'
    assert all(case['status'] == 'not_run' for case in report['cases'][1:])
    assert report['cases'][0]['notes_paths'] == []
    assert Path(report['cases'][0]['events_path']).is_file()
    assert 'cancel_requested' in Path(report['cases'][0]['events_path']).read_text()


@pytest.mark.asyncio
async def test_call_budget_is_real_and_existing_library_is_rejected(tmp_path):
    from topicwatch.controlled_eval import run_inputs
    settings = Settings(data_dir=tmp_path / 'bounded', max_model_calls=2)
    inputs = read_pack(synthetic_pack(tmp_path / 'pack.zip'))[:1]
    report = await run_inputs(inputs, settings, model_provider=SyntheticActions())
    case = report['cases'][0]
    assert case['budget']['model_calls'] == 2
    assert case['status'] == 'completed_with_warnings'
    assert case['notes_paths'] == []
    assert 'budget exhausted' in case['stop_reason']
    with pytest.raises(FileExistsError):
        await run_inputs(inputs, settings, model_provider=SyntheticActions())


def test_controlled_cli_missing_model_configuration_is_helpful_and_never_falls_back(tmp_path, monkeypatch, capsys):
    from topicwatch import evaluation
    monkeypatch.setattr(Settings, 'from_env', classmethod(lambda cls: cls(llm_model='', llm_api_key='')))
    output = tmp_path / 'report.json'
    result = evaluation.main(['--mode', 'controlled-model', '--zip', str(tmp_path / 'absent.zip'),
                              '--output', str(output), '--data-dir', str(tmp_path / 'data')])
    assert result == 2
    captured = capsys.readouterr()
    assert 'LLM_MODEL' in captured.err and 'LLM_API_KEY' in captured.err
    assert 'no fixture fallback' in captured.err
    assert not output.exists()
    assert not (tmp_path / 'data').exists()


def test_subprocess_worker_uses_input_only_manifest_and_synthetic_injection(tmp_path):
    import os
    import sys

    from topicwatch import evaluation
    assert hasattr(evaluation, 'own_worker'), 'bounded subprocess owner missing'
    inputs = read_pack(synthetic_pack(tmp_path / 'pack.zip'))
    data_dir = tmp_path / 'worker-data'
    code = (
        'from test_controlled_eval import SyntheticActions; '
        'from topicwatch.controlled_eval import worker_main; '
        f'raise SystemExit(worker_main(["--data-dir", {str(data_dir)!r}], model_provider=SyntheticActions()))'
    )
    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).parent)}
    outcome = evaluation.own_worker([sys.executable, '-c', code], json.dumps(inputs).encode(),
                                    timeout_seconds=10, env=env)
    assert outcome == {'status': 'finished', 'returncode': 0}
    report = json.loads((data_dir / 'controlled-report.json').read_text())
    assert report['model_checks'] == 'synthetic_provider_execution'
    assert len(report['cases']) == 4
    assert all(case['counters']['new'] == 1 for case in report['cases'])
    assert 'EVALUATOR_ONLY' not in (data_dir / 'inputs.json').read_text()


def test_process_owner_timeout_terminates_and_reaps_child(tmp_path):
    import os
    import sys

    from topicwatch import evaluation
    assert hasattr(evaluation, 'own_worker'), 'bounded subprocess owner missing'
    pid_path = tmp_path / 'child.pid'
    code = f'import os,time,pathlib; pathlib.Path({str(pid_path)!r}).write_text(str(os.getpid())); time.sleep(30)'
    outcome = evaluation.own_worker([sys.executable, '-c', code], b'[]', timeout_seconds=0.3)
    assert outcome['status'] == 'timed_out'
    assert outcome['returncode'] is not None
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_path.read_text()), 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('inputs', [[], [{'path': 'EXPECTED.md', 'text': 'answer'}],
                                  [{'path': 'pack/traps/research-study/EXPECTED.md', 'text': 'answer'}],
                                  [{'path': 'pack/traps/research-study/a.txt', 'text': 'source', 'label': 'secret'}],
                                  [{'path': 'pack/traps/research-study/a.txt', 'text': 'x' * 2_000_001}]],
                         ids=['empty', 'answer', 'nested-answer', 'label-field', 'oversized'])
async def test_worker_rejects_unscoped_or_oversized_manifests_before_creating_data(tmp_path, inputs):
    from topicwatch.controlled_eval import run_inputs
    settings = Settings(data_dir=tmp_path / 'data')
    with pytest.raises(ValueError, match='input'):
        await run_inputs(inputs, settings, model_provider=SyntheticActions())
    assert not settings.data_dir.exists()


@pytest.mark.asyncio
async def test_live_action_adapter_uses_only_mocked_model_endpoint_and_redacts_keys(tmp_path):
    import httpx

    from topicwatch.controlled_eval import UNUSED_SEARCH_KEY, model_settings, run_inputs
    from topicwatch.providers.live import LiveProvider

    settings = model_settings(Settings(data_dir=tmp_path / 'http-mock', llm_base_url='https://model.example/v1',
                                       llm_model='synthetic-http-model', llm_api_key='synthetic-model-key',
                                       search_api_key='must-not-be-used-search-key'))
    assert settings.search_api_key == UNUSED_SEARCH_KEY
    synthetic = SyntheticActions()
    requests = []

    async def respond(request):
        requests.append(request)
        assert str(request.url) == 'https://model.example/v1/chat/completions'
        payload = json.loads(request.content)
        context = json.loads(payload['messages'][1]['content'])
        action = await synthetic.action(context)
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(action)},
                                                      'finish_reason': 'stop'}]})

    provider = LiveProvider(settings, transport=httpx.MockTransport(respond))
    report = await run_inputs(read_pack(synthetic_pack(tmp_path / 'pack.zip')), settings, model_provider=provider)
    assert report['model_checks'] == 'synthetic_provider_execution'
    assert len(requests) == sum(case['model_actions_succeeded'] for case in report['cases'])
    assert all(case['model_actions_succeeded'] == case['model_actions_attempted'] for case in report['cases'])
    assert all(case['counters']['new'] == 1 for case in report['cases'])
    for context in synthetic.contexts:
        text = json.dumps(context)
        assert 'synthetic-model-key' not in text
        assert 'must-not-be-used-search-key' not in text
        assert 'EVALUATOR_ONLY' not in text


@pytest.mark.asyncio
async def test_model_failure_is_reported_with_real_counts_without_secret_exception_body(tmp_path):
    from topicwatch.controlled_eval import run_inputs

    class BrokenActions(SyntheticActions):
        async def action(self, context):
            raise RuntimeError('untrusted upstream body with synthetic-secret')

    settings = Settings(data_dir=tmp_path / 'failed', llm_api_key='synthetic-secret')
    report = await run_inputs(read_pack(synthetic_pack(tmp_path / 'pack.zip'))[:1], settings,
                              model_provider=BrokenActions())
    assert report['execution_status'] == 'failed'
    case = report['cases'][0]
    assert case['status'] == 'failed'
    assert case['model_actions_attempted'] == 1
    assert case['model_actions_succeeded'] == 0
    assert case['notes_paths'] == []
    assert 'synthetic-secret' not in json.dumps(report)
    assert 'untrusted upstream body' not in Path(case['events_path']).read_text()


def test_controlled_cli_collects_real_subprocess_artifacts_with_explicit_test_injection(tmp_path, monkeypatch):
    import os
    import sys

    from topicwatch import evaluation

    settings = Settings(llm_model='synthetic-config', llm_api_key='synthetic-key',
                        proxy_url='http://127.0.0.1:7897')
    monkeypatch.setattr(Settings, 'from_env', classmethod(lambda cls: settings))
    original_owner = evaluation.own_worker
    pack = synthetic_pack(tmp_path / 'pack.zip')
    root = tmp_path / 'data'
    root.mkdir()
    existing = root / 'existing-library.txt'
    existing.write_text('Keep existing user data')

    def injected_owner(command, payload, *, timeout_seconds, env):
        assert env.get('TOPICWATCH_PROXY_URL') == settings.proxy_url
        assert 'SEARCH_API_KEY' not in env
        assert 'synthetic-key' not in repr(command)
        assert str(pack) not in repr(command)
        assert b'EVALUATOR_ONLY' not in payload
        code = ('import sys; from test_controlled_eval import SyntheticActions; '
                'from topicwatch.controlled_eval import worker_main; '
                'raise SystemExit(worker_main(sys.argv[1:], model_provider=SyntheticActions()))')
        return original_owner([sys.executable, '-c', code, *command[3:]], payload,
                              timeout_seconds=timeout_seconds,
                              env={**os.environ, **env, 'PYTHONPATH': str(Path(__file__).parent)})

    monkeypatch.setattr(evaluation, 'own_worker', injected_owner)
    output = tmp_path / 'result.json'
    assert evaluation.main(['--mode', 'controlled-model', '--zip', str(pack), '--data-dir', str(root),
                            '--output', str(output)]) == 0
    report = json.loads(output.read_text())
    assert report['worker'] == {'status': 'finished', 'returncode': 0}
    assert report['model_checks'] == 'synthetic_provider_execution'
    assert report['input_count'] == len(report['cases']) == 4
    assert Path(report['data_dir']).parent == root
    assert existing.read_text() == 'Keep existing user data'


def test_worker_signal_cancels_real_runtime_before_owner_deadline_cleanup(tmp_path):
    import os
    import sys

    from topicwatch.evaluation import own_worker

    data_dir = tmp_path / 'cancelled-worker'
    code = '\n'.join([
        'import asyncio',
        'from test_controlled_eval import SyntheticActions',
        'from topicwatch.controlled_eval import worker_main',
        'class WaitingActions(SyntheticActions):',
        '    async def action(self, context):',
        '        await asyncio.Event().wait()',
        f'raise SystemExit(worker_main(["--data-dir", {str(data_dir)!r}], model_provider=WaitingActions()))',
    ])
    outcome = own_worker([sys.executable, '-c', code],
                         json.dumps(read_pack(synthetic_pack(tmp_path / 'pack.zip'))).encode(),
                         timeout_seconds=2,
                         env={**os.environ, 'PYTHONPATH': str(Path(__file__).parent)})
    assert outcome['status'] == 'timed_out'
    report = json.loads((data_dir / 'controlled-report.json').read_text())
    assert report['execution_status'] == 'cancelled'
    case = report['cases'][0]
    assert case['status'] == 'cancelled'
    assert case['model_actions_attempted'] == 1
    assert case['model_actions_succeeded'] == 0
    assert 'cancel_requested' in Path(case['events_path']).read_text()
