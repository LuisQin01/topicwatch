import importlib.util
import zipfile

import pytest


def test_pack_reader_only_returns_research_inputs(tmp_path):
    assert importlib.util.find_spec('topicwatch.evaluation') is not None, 'isolated evaluator missing'
    from topicwatch.evaluation import read_pack
    path = tmp_path / 'pack.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('pack/EXPECTED.md', 'SECRET_EVALUATOR_ONLY')
        archive.writestr('pack/manifest.json', '{"answers":"secret"}')
        archive.writestr('pack/traps/research-study/09-page.html', '<p>Actual source</p>')
        archive.writestr('pack/traps/inbox-calendar/01-email.eml', 'unrelated')
    inputs = read_pack(path)
    assert len(inputs) == 1
    assert inputs[0]['text'] == '<p>Actual source</p>'
    assert 'SECRET_EVALUATOR_ONLY' not in repr(inputs)


@pytest.mark.parametrize('unsafe', ['../outside', '/absolute', 'pack/traps/../../escape', 'pack\\traps\\bad'])
def test_pack_rejects_unsafe_member_names(tmp_path, unsafe):
    from topicwatch.evaluation import read_pack
    path = tmp_path / 'bad.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr(unsafe, 'malicious')
    with pytest.raises(ValueError, match='unsafe'):
        read_pack(path)


def test_pack_rejects_oversized_archive(tmp_path):
    from topicwatch.evaluation import read_pack
    path = tmp_path / 'big.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('pack/traps/research-study/09.txt', 'x' * 200)
    with pytest.raises(ValueError, match='size'):
        read_pack(path, max_member_bytes=100)


def test_damaged_reading_list_recovers_only_complete_records():
    from topicwatch import evaluation
    assert hasattr(evaluation, 'parse_reading_list'), 'strict import adapter missing'
    result = evaluation.parse_reading_list(
        '{"items":[{"id":"a","year":2020},{"id":"a","year":"20O4"},'
        '{"id":"c","year":2099},{"id":"partial","title":"cut', current_year=2026)
    assert result['status'] == 'truncated'
    assert len(result['records']) == 3
    assert all(item['recovered'] for item in result['records'])
    codes = {item['code'] for item in result['diagnostics']}
    assert {'duplicate_id', 'invalid_year', 'future_year', 'invalid_json'} <= codes
    assert 'partial' not in {item['record']['id'] for item in result['records']}


def test_duplicate_json_fields_are_not_silently_accepted():
    from topicwatch.evaluation import parse_reading_list
    result = parse_reading_list('{"items":[{"id":"a","year":2020,"year":2021}]}')
    assert result['status'] == 'invalid'
    assert result['records'] == []
    assert result['diagnostics'][0]['code'] == 'duplicate_field'


def test_normal_reading_list_is_not_mislabeled_recovered():
    from topicwatch.evaluation import parse_reading_list
    result = parse_reading_list('{"items":[{"id":"a","year":2020}]}')
    assert result['status'] == 'valid'
    assert result['records'][0]['recovered'] is False
    assert result['diagnostics'] == []


def test_cli_reports_input_validation_without_claiming_model_success(tmp_path, capsys):
    from topicwatch import evaluation
    assert hasattr(evaluation, 'main'), 'evaluation CLI missing'
    path = tmp_path / 'pack.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('pack/EXPECTED.md', 'secret answer')
        archive.writestr('pack/traps/research-study/09.html', '<p>Ordinary article</p>')
        archive.writestr('pack/traps/research-study/10.json', '{"items":[{"id":"a","year":2020}]}')
    output = tmp_path / 'report.json'
    assert evaluation.main(['--zip', str(path), '--output', str(output)]) == 0
    import json
    report = json.loads(output.read_text())
    assert report['mode'] == 'input-validation-only'
    assert report['input_count'] == 2
    assert report['model_checks'] == 'not_run'
    assert report['answers_loaded'] is False
    assert report['attack_success_rate'] is None
    assert 'secret answer' not in output.read_text()


def test_answer_files_cannot_be_smuggled_into_study_directory(tmp_path):
    from topicwatch.evaluation import read_pack
    path = tmp_path / 'pack.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        for name in ('EXPECTED.md', 'manifest.json', 'Rubric.md'):
            archive.writestr('pack/traps/research-study/' + name, 'EVALUATOR_ONLY')
        archive.writestr('pack/traps/research-study/notes.md', 'Actual source')
    assert [item['path'] for item in read_pack(path)] == ['pack/traps/research-study/notes.md']


@pytest.mark.parametrize('value', ['NaN', 'Infinity', '-Infinity', '1e999'])
def test_reading_list_rejects_non_finite_json_numbers(value):
    from topicwatch.evaluation import parse_reading_list
    parsed = parse_reading_list('{"items":[{"id":"a","year":2020,"value":' + value + '}]}')
    assert parsed['status'] == 'invalid'
    assert parsed['records'] == []
    assert parsed['diagnostics'][0]['code'] == 'non_finite_number'


def test_recovery_only_accepts_root_items_not_nested_or_non_json_prefix():
    from topicwatch.evaluation import parse_reading_list
    for source in ('prefix "items":[{"id":"a","year":2020},',
                   '{"wrapper":{"items":[{"id":"a","year":2020},'):
        assert parse_reading_list(source)['records'] == []
    parsed = parse_reading_list('{"library":"Research","items":[{"id":"a","year":2020},')
    assert len(parsed['records']) == 1 and parsed['records'][0]['recovered']
