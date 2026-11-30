"""Real public source smoke; metadata discovery is not content/quality approval."""
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from topicwatch.config import Settings
from topicwatch.providers.protocol import redact
from topicwatch.providers.sources import search_sources


async def main():
    settings = Settings.from_env()
    output = Path('verification') / ('p1-source-probe-' + datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ') + '.json')
    results = []
    for config in [{'provider': 'arxiv'}, {'provider': 'crossref'},
                   {'provider': 'rss', 'feed_urls': ['https://rss.arxiv.org/rss/cs.AI']}]:
        row = {'provider': config['provider'], 'config': config, 'query': 'robot learning',
               'limit': 2, 'automatic_retries': 0, 'provenance': 'real_public_api'}
        try:
            hits = await search_sources(config, row['query'], row['limit'], [], proxy_url=settings.proxy_url)
            row.update(status='success', result_count=len(hits), results=hits)
        except Exception as exc:  # noqa: BLE001 -- safe probe result, no upstream payload
            row.update(status='failed', error_type=type(exc).__name__)
        results.append(redact(row, (settings.llm_api_key, settings.search_api_key)))
        output.write_text(json.dumps(results, ensure_ascii=False, indent=2) + '\n')
        print(json.dumps({'provider': row['provider'], 'status': row['status'], 'result_count': row.get('result_count')}), flush=True)
    print('report=' + str(output))
    return 0 if all(row['status'] == 'success' and row['result_count'] > 0 for row in results) else 1


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
