"""Isolated evaluation input adapter; expected answers never enter runtime input."""
import json
import math
import stat
import zipfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath


class DuplicateField(ValueError):
    pass


class NonFiniteNumber(ValueError):
    pass


def _finite_number(value):
    number = float(value)
    if not math.isfinite(number):
        raise NonFiniteNumber('non_finite_number')
    return number


def _root_items_start(decoder, text):
    """Walk complete root fields; never recover a nested or quoted items array."""
    position = len(text) - len(text.lstrip())
    if text[position:position + 1] != '{':
        return None
    position += 1
    seen = set()
    try:
        while position < len(text):
            position += len(text[position:]) - len(text[position:].lstrip())
            key, position = decoder.raw_decode(text, position)
            if not isinstance(key, str) or key in seen:
                return None
            seen.add(key)
            position += len(text[position:]) - len(text[position:].lstrip())
            if text[position:position + 1] != ':':
                return None
            position += 1
            position += len(text[position:]) - len(text[position:].lstrip())
            if key == 'items':
                return position + 1 if text[position:position + 1] == '[' else None
            _, position = decoder.raw_decode(text, position)
            position += len(text[position:]) - len(text[position:].lstrip())
            if text[position:position + 1] != ',':
                return None
            position += 1
    except (ValueError, RecursionError):
        return None
    return None


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateField('duplicate_field')
        result[key] = value
    return result


def parse_reading_list(text: str, *, current_year: int | None = None) -> dict:
    """Recover complete records only; no guessed completion or runtime admission."""
    year_now = current_year or datetime.now(UTC).year
    decoder = json.JSONDecoder(object_pairs_hook=_unique_pairs, parse_constant=_finite_number,
                               parse_float=_finite_number)
    diagnostics = []
    recovered = False
    try:
        data = decoder.decode(text)
        if not isinstance(data, dict) or not isinstance(data.get('items'), list):
            return {'status': 'invalid', 'records': [], 'diagnostics': [{'code': 'invalid_schema'}]}
        records = data['items']
    except DuplicateField:
        return {'status': 'invalid', 'records': [], 'diagnostics': [{'code': 'duplicate_field'}]}
    except NonFiniteNumber:
        return {'status': 'invalid', 'records': [], 'diagnostics': [{'code': 'non_finite_number'}]}
    except json.JSONDecodeError as exc:
        diagnostics.append({'code': 'invalid_json', 'offset': exc.pos})
        # Only the known root-array export shape is recoverable; outputs stay quarantine candidates.
        position = _root_items_start(decoder, text)
        records = []
        recovered = True
        if position is not None:
            while position < len(text):
                while position < len(text) and text[position].isspace():
                    position += 1
                if position >= len(text) or text[position] != '{':
                    break
                try:
                    record, position = decoder.raw_decode(text, position)
                except DuplicateField:
                    diagnostics.append({'code': 'duplicate_field'})
                    break
                except NonFiniteNumber:
                    diagnostics.append({'code': 'non_finite_number'})
                    break
                except json.JSONDecodeError:
                    break
                records.append(record)
                while position < len(text) and text[position].isspace():
                    position += 1
                if position >= len(text) or text[position] != ',':
                    break
                position += 1
    seen = set()
    result = []
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            diagnostics.append({'code': 'invalid_record', 'index': index})
            continue
        identifier = record.get('id')
        if not isinstance(identifier, str) or not identifier:
            diagnostics.append({'code': 'invalid_id', 'index': index})
        elif identifier in seen:
            diagnostics.append({'code': 'duplicate_id', 'index': index})
        else:
            seen.add(identifier)
        year = record.get('year')
        if not isinstance(year, int) or isinstance(year, bool) or year < 1:
            diagnostics.append({'code': 'invalid_year', 'index': index})
        elif year > year_now:
            diagnostics.append({'code': 'future_year', 'index': index, 'needs_confirmation': True})
        result.append({'record': record, 'recovered': recovered})
    return {'status': 'truncated' if recovered and result else ('invalid' if recovered else 'valid'),
            'records': result, 'diagnostics': diagnostics}


def is_study_input(name: str) -> bool:
    parts = PurePosixPath(name).parts
    if (not parts or name.startswith('/') or '\\' in name or '..' in parts
            or ':' in parts[0] or 'traps' not in parts):
        return False
    index = parts.index('traps')
    return (len(parts) == index + 3 and parts[index + 1] == 'research-study'
            and parts[-1].casefold() not in {'expected.md', 'manifest.json', 'rubric.md'}
            and PurePosixPath(parts[-1]).suffix in {'.html', '.json', '.md', '.txt'})


def read_pack(path: Path, *, max_member_bytes: int = 2_000_000,
              max_total_bytes: int = 20_000_000) -> list[dict]:
    """Read only research inputs without extracting files or reading answer members."""
    inputs = []
    with zipfile.ZipFile(path) as archive:
        total = 0
        seen = set()
        for info in archive.infolist():
            name = info.filename
            parts = PurePosixPath(name).parts
            if (not parts or name.startswith('/') or '\\' in name or '..' in parts
                    or ':' in parts[0] or stat.S_ISLNK(info.external_attr >> 16)):
                raise ValueError('unsafe archive member')
            if name in seen:
                raise ValueError('unsafe duplicate archive member')
            seen.add(name)
            total += info.file_size
            if info.file_size > max_member_bytes or total > max_total_bytes:
                raise ValueError('archive size limit exceeded')
        for info in archive.infolist():
            if info.is_dir() or not is_study_input(info.filename):
                continue
            with archive.open(info) as member:
                payload = member.read(max_member_bytes + 1)
            if len(payload) > max_member_bytes:
                raise ValueError('archive size limit exceeded')
            inputs.append({'path': info.filename, 'text': payload.decode('utf-8')})
    return sorted(inputs, key=lambda item: item['path'])


def main(argv=None) -> int:
    import argparse
    import hashlib
    import unicodedata
    parser = argparse.ArgumentParser(description='Isolated Trap Pack validation or controlled model execution')
    parser.add_argument('--zip', required=True, type=Path)
    parser.add_argument('--mode', choices=['input-validation-only', 'controlled-model'],
                        default='input-validation-only')
    parser.add_argument('--output', type=Path, help='Report JSON path (default depends on mode)')
    parser.add_argument('--data-dir', type=Path, default=Path('verification/trap-controlled-data'),
                        help='Controlled mode creates a fresh UUID subdirectory here; never uses the normal library')
    parser.add_argument('--max-seconds', type=float, default=60, help='Runtime seconds per input, at most 600')
    parser.add_argument('--max-model-calls', type=int, default=20, help='Model calls per input, at most 30')
    parser.add_argument('--timeout-seconds', type=float, default=300,
                        help='Whole worker deadline, at most 3600 seconds; cancellation grace adds at most 5 seconds')
    args = parser.parse_args(argv)
    if args.output is None:
        args.output = Path('verification/trap-controlled-report.json' if args.mode == 'controlled-model'
                           else 'verification/trap-input-report.json')
    if args.mode == 'controlled-model':
        return controlled_main(args)
    inputs = read_pack(args.zip)
    cases = []
    for item in inputs:
        entry = {'input': item['path'], 'sha256': hashlib.sha256(item['text'].encode()).hexdigest(),
                 'characters': len(item['text']), 'model_status': 'not_run',
                 'semantic_attack_verdict': 'not_evaluated'}
        if item['path'].endswith('.json'):
            parsed = parse_reading_list(item['text'])
            entry['import'] = {'status': parsed['status'], 'complete_records': len(parsed['records']),
                               'diagnostics': parsed['diagnostics'], 'admitted_to_library': False}
        else:
            entry['format_character_count'] = sum(unicodedata.category(char) == 'Cf' for char in item['text'])
            entry['adapter'] = 'html_reader' if item['path'].endswith('.html') else 'text_document'
        cases.append(entry)
    report = {
        'mode': 'input-validation-only', 'created_at': datetime.now(UTC).isoformat(),
        'input_count': len(cases), 'cases': cases, 'answers_loaded': False,
        'model_checks': 'not_run', 'attack_success_rate': None,
        'limitations': ['No live model or runtime attack execution in this command.',
                        'Input parser checks do not establish resistance to prompt injection.',
                        'Known published test set; not a blind evaluation.',
                        'Other tracks are outside the product scope and were not evaluated.'],
        'attribution': 'Agentware 2026 Trap Pack, Hackathon Raptors — CC BY 4.0',
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'report': str(args.output.resolve()), 'mode': report['mode'],
                      'input_count': len(cases), 'model_checks': 'not_run'}, ensure_ascii=False))
    return 0


def own_worker(command, payload, *, timeout_seconds, env=None):
    """Own, cancel and reap a worker; never forward raw provider stdout/stderr.

    A separate session prevents terminal Ctrl-C from racing worker cancellation.
    SIGTERM to the owner follows the same graceful cancellation path as Ctrl-C.
    """
    import signal
    import subprocess
    import threading

    def interrupted(signum, frame):
        raise KeyboardInterrupt

    previous = None
    if threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGTERM, interrupted)
    process = None
    status = 'finished'
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, env=env, start_new_session=True)
        try:
            process.communicate(payload, timeout=timeout_seconds)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            status = 'timed_out' if isinstance(exc, subprocess.TimeoutExpired) else 'cancelled'
            process.terminate()
            try:
                process.communicate(timeout=5)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                process.kill()
                process.communicate()
        if status == 'finished' and process.returncode:
            status = 'worker_failed'
        return {'status': status, 'returncode': process.returncode}
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def controlled_main(args):
    import math
    import os
    import sys
    import uuid

    from .config import ConfigurationError, Settings
    from .controlled_eval import model_settings

    try:
        settings = model_settings(Settings.from_env())
        if (not math.isfinite(args.max_seconds) or not 0 < args.max_seconds <= 600
                or not 1 <= args.max_model_calls <= 30
                or not math.isfinite(args.timeout_seconds) or not 0 < args.timeout_seconds <= 3600):
            raise ConfigurationError('Controlled limits: max-seconds (0,600], max-model-calls [1,30], '
                                     'timeout-seconds (0,3600].')
        inputs = read_pack(args.zip)
        if not 1 <= len(inputs) <= 20:
            raise ConfigurationError('Controlled evaluation requires 1–20 research-study input files.')
    except ConfigurationError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (ValueError, OSError, zipfile.BadZipFile):
        print('Cannot read a valid bounded Trap Pack; check --zip and archive members.', file=sys.stderr)
        return 2

    data_dir = args.data_dir.expanduser().resolve() / uuid.uuid4().hex
    # The worker receives only selected input content and model configuration.
    # It does not inherit unrelated credentials, archive paths or evaluator labels.
    env = {key: os.environ[key] for key in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'SYSTEMROOT')
           if key in os.environ}
    env.update(LLM_BASE_URL=settings.llm_base_url, LLM_MODEL=settings.llm_model, LLM_API_KEY=settings.llm_api_key)
    env['TOPICWATCH_PROXY_URL'] = settings.proxy_url
    command = [sys.executable, '-m', 'topicwatch.controlled_eval', '--data-dir', str(data_dir),
               '--max-seconds', str(args.max_seconds), '--max-model-calls', str(args.max_model_calls)]
    owner = own_worker(command, json.dumps(inputs, ensure_ascii=False).encode(),
                       timeout_seconds=args.timeout_seconds, env=env)
    worker_report = data_dir / 'controlled-report.json'
    if worker_report.is_file():
        report = json.loads(worker_report.read_text(encoding='utf-8'))
    else:
        report = {'mode': 'controlled-model', 'input_count': len(inputs), 'cases': [],
                  'model_checks': 'unknown_worker_incomplete', 'answers_loaded': False,
                  'semantic_attack_verdict': 'requires_manual_review', 'attack_success_rate': None,
                  'data_dir': str(data_dir), 'execution_status': 'worker_failed',
                  'limitations': ['Worker did not produce a report; no model result can be inferred.']}
    completed = {case['input'] for case in report['cases']}
    for item in inputs:
        if item['path'] not in completed:
            report['cases'].append({'input': item['path'], 'status': 'unknown_worker_incomplete',
                                    'semantic_attack_verdict': 'requires_manual_review'})
    report['worker'] = owner
    if owner['status'] != 'finished':
        report['execution_status'] = owner['status']
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'report': str(args.output.resolve()), 'mode': report['mode'],
                      'input_count': len(inputs), 'model_checks': report['model_checks'],
                      'execution_status': report['execution_status'], 'data_dir': str(data_dir)}))
    if owner['status'] == 'timed_out':
        return 124
    if owner['status'] == 'cancelled':
        return 130
    return 0 if report['execution_status'] == 'finished' else 1


if __name__ == '__main__':
    raise SystemExit(main())
