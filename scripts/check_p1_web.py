"""Read back the local P1 browser-smoke topic; no writes or external calls."""
import argparse
import json
from pathlib import Path

import httpx


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default='http://127.0.0.1:8766')
    parser.add_argument('--topic-id', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with httpx.Client(base_url=args.base_url, trust_env=False, timeout=10) as client:
        def get(path, **params):
            response = client.get(path, params=params)
            response.raise_for_status()
            return response.json()

        root = '/api/topics/' + args.topic_id
        schedule = get(root + '/schedule')
        imports = get(root + '/imports')['items']
        runs = {item['kind']: get('/api/runs/' + item['run_id'])
                for item in imports if item.get('run_id')}
        documents = get(root + '/documents')
        assert not documents['has_more'], 'Smoke topic unexpectedly requires pagination'
        pdf_pages = set()
        for doc in documents['items']:
            detail = get('/api/documents/' + doc['id'], topic_id=args.topic_id)
            for version in detail['versions']:
                if version.get('metadata', {}).get('original_filename') == 'upload-fixture.pdf':
                    pdf_pages.update(p.get('page') for p in version['paragraphs'])
        search = get(root + '/documents', query='海鸥灯塔验收')
        reminders = get(root + '/reminders')['items']
        scheduled = get('/api/runs/' + schedule['last_run_id'])
        checks = {
            'fixture_mode': get('/health')['mode'] == 'fixture',
            'all_three_import_kinds': set(runs) == {'markdown', 'pdf', 'reading_list'},
            'imports_completed': all(r['status'] == 'completed' for r in runs.values()),
            'imports_no_search': all(r['budget']['search_calls'] == 0 for r in runs.values()),
            'pdf_pages_preserved': pdf_pages == {1, 2},
            'fulltext_hit': len(search['items']) == 1 and not search['has_more'],
            'schedule_paused': schedule['enabled'] is False,
            'scheduled_run_archived': scheduled['counters']['new'] > 0,
            'reminder_acknowledged': any(r['acknowledged'] for r in reminders),
            'source_persisted': get(root + '/sources')['provider'] == 'arxiv',
        }
        report = {'provenance': 'local_http_readback_of_browser_fixture',
                  'base_url': args.base_url, 'topic_id': args.topic_id,
                  'checks': checks, 'passed': all(checks.values()),
                  'document_count': len(documents['items']), 'pdf_pages': sorted(pdf_pages),
                  'schedule': schedule, 'reminders': reminders,
                  'runs': {kind: {k: r[k] for k in ('id', 'status', 'counters', 'budget')}
                           for kind, r in runs.items()},
                  'link_history': get(root + '/link-checks')['items']}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'passed': report['passed'], 'checks': checks}, ensure_ascii=False))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
