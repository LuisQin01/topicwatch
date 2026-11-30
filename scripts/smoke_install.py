"""Run a fresh-venv fixture smoke test; never contacts search/model services."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = Path.home() / '.hermes' / 'cache' / 'scratch'
SCRATCH.mkdir(parents=True, exist_ok=True)
WORK = Path(tempfile.mkdtemp(prefix='topicwatch-install-', dir=SCRATCH))
OUT = ROOT / 'verification'
OUT.mkdir(exist_ok=True)
env = {**os.environ, 'UV_PROJECT_ENVIRONMENT': str(WORK / 'venv'),
       'TOPICWATCH_DATA_DIR': str(WORK / 'data'), 'TOPICWATCH_MODE': 'fixture'}
started = time.monotonic()
install = subprocess.run(['uv', 'sync', '--locked', '--no-dev', '--python', '3.12'],
                         cwd=ROOT, env=env, text=True, capture_output=True, timeout=240)
(OUT / 'fresh-install.log').write_text(install.stdout + install.stderr)
if install.returncode:
    raise SystemExit(install.returncode)
run = subprocess.run([str(WORK / 'venv' / 'bin' / 'topicwatch'), 'demo', '--mode', 'fixture'],
                     cwd=ROOT, env=env, text=True, capture_output=True, timeout=60)
(OUT / 'fixture-cli.json').write_text(run.stdout)
(OUT / 'fixture-cli.stderr').write_text(run.stderr)
if run.returncode:
    raise SystemExit(run.returncode)
result = json.loads(run.stdout)
with sqlite3.connect(WORK / 'data' / 'topicwatch.sqlite3') as db:
    integrity = db.execute('PRAGMA integrity_check').fetchone()[0]
    memberships = db.execute('SELECT count(*) FROM topic_documents').fetchone()[0]
notes = list((WORK / 'data' / 'topics').glob('*/notes/*.md'))
assert result['dedupe_verified'] is True
assert result['runs'][0]['counters']['new'] == 2
assert result['runs'][1]['counters']['new'] == 0
assert result['runs'][1]['counters']['duplicate'] == 3
assert integrity == 'ok'
assert len(notes) == memberships == 2
report = {'mode': 'fixture', 'fresh_venv': True, 'cold_download': False,
          'elapsed_seconds': round(time.monotonic() - started, 3),
          'data_dir': str(WORK / 'data'), 'sqlite_integrity': integrity,
          'notes': len(notes), 'memberships': memberships,
          'runs': [{'id': r['id'], 'status': r['status'], 'counters': r['counters'],
                    'budget': r['budget']} for r in result['runs']]}
(OUT / 'install-smoke.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
print(json.dumps(report, ensure_ascii=False, indent=2))
