"""Verify a real public read only; does not claim live search/model success."""
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from topicwatch.reader import Reader


async def main():
    url = 'https://docs.tavily.com/documentation/api-reference/endpoint/search'
    reader = Reader()
    report = {'mode': 'live-reader-only', 'url': url, 'at': datetime.now(UTC).isoformat(),
              'search_called': False, 'model_called': False}
    try:
        document = await reader.read(url)
        report.update(status='passed', final_url=document['final_url'], title=document['title'],
                      paragraphs=len(document['paragraphs']), characters=len(document['body']),
                      limitations=document['limitations'])
        assert document['paragraphs'] and document['body']
    except Exception as exc:
        report.update(status='failed', error_type=type(exc).__name__)
    finally:
        await reader.aclose()
    path = Path(__file__).resolve().parents[1] / 'verification' / 'public-reader.json'
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return report['status'] == 'passed'


if __name__ == '__main__':
    raise SystemExit(0 if asyncio.run(main()) else 1)
