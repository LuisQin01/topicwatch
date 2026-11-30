"""Explicit synthetic demonstration provider. Never makes a network call."""

from copy import deepcopy
from urllib.parse import urlsplit

from topicwatch.security.urls import validate_public_url


class FixtureProvider:
    def __init__(self):
        self._query = 'AI Agent 评测'

    def _documents(self):
        topic = self._query[:200]
        materials = {
            'methods': ('合成示例：评测方法', [
                f'这是一份关于「{topic}」的合成测试资料，不代表实际研究发现。',
                '示例方法要求固定输入数据、保存评分规则，并分别报告任务成功率与证据支持情况。',
                '引用原文只能证明来源这样表述，无法替代对实验结论的独立验证。',
            ]),
            'reproducibility': ('合成示例：复现记录', [
                f'这份「{topic}」复现记录用于演示资料库增量更新，所有实验描述均为合成数据。',
                '复现记录应包含环境配置、来源版本和失败案例，以便在同样输入下比较结果。',
            ]),
            'cooking': ('合成示例：蔬菜汤', [
                '这份合成食谱介绍蔬菜汤的烹饪方法，与技术研究主题无关。',
                '清洗蔬菜后切块，加水煮熟；该资料没有讨论研究方法或实验评测。',
            ]),
        }
        result = {}
        for slug, (title, texts) in materials.items():
            url = f'https://fixture.example/{slug}'
            result[url] = {'url': url, 'final_url': url, 'title': title,
                           'paragraphs': [{'id': f'p{i:03d}', 'text': text} for i, text in enumerate(texts, 1)],
                           'body': '\n\n'.join(texts),
                           'metadata': {'type': 'text', 'language': 'zh', 'author': None,
                                        'published_date': None, 'synthetic': True, 'extractor_version': 'fixture-v1'},
                           'limitations': ['fixture 合成材料，仅验证流程，不代表真实搜索或模型质量。']}
        alias = 'https://fixture.example/methods-mirror'
        result[alias] = dict(deepcopy(result['https://fixture.example/methods']), url=alias, final_url=alias)
        return result

    async def search(self, query: str, limit: int, allowed_domains: list[str]) -> list[dict]:
        self._query = query
        docs = self._documents()
        hits = []
        for url in ['https://fixture.example/methods', 'https://fixture.example/reproducibility',
                    'https://fixture.example/methods-mirror', 'https://fixture.example/cooking',
                    'https://fixture.example/unavailable']:
            try:
                validate_public_url(url, allowed_domains)
            except ValueError:
                continue
            doc = docs.get(url)
            hits.append({'url': url, 'title': doc['title'] if doc else '合成示例：读取失败',
                         'snippet': 'fixture 合成搜索结果，不作为正文证据。'})
        return hits[:max(0, min(limit, 20))]

    async def read(self, url: str) -> dict:
        docs = self._documents()
        if url not in docs:
            raise ValueError('Synthetic fixture source unavailable')
        return deepcopy(docs[url])

    async def action(self, context: dict) -> dict:
        topic = context['topic']
        self._query = topic['title']
        candidates = context.get('candidates', [])
        if not candidates:
            # In a restricted fixture scope no source can match, so terminate honestly.
            allowed = topic.get('allowed_domains', [])
            if allowed:
                try:
                    validate_public_url('https://fixture.example/', allowed)
                except ValueError:
                    return {'tool': 'finish_run', 'arguments': {'reason': 'fixture 域名不在允许范围内，无可用合成来源。'}}
            return {'tool': 'search_sources', 'arguments': {'query': topic['title'], 'limit': 5}}
        for candidate in candidates:
            if candidate.get('outcome') or candidate.get('read_status') == 'failed':
                continue
            if candidate.get('read_status') != 'read':
                return {'tool': 'read_source', 'arguments': {'candidate_id': candidate['id']}}
            if urlsplit(candidate['url']).path == '/cooking':
                return {'tool': 'propose_note', 'arguments': {'candidate_id': candidate['id'],
                        'decision': 'exclude', 'reason': '合成食谱未涉及目标研究主题。', 'note': None}}
            doc = candidate['document']
            evidence = [{'id': f'{p["id"]}-e01', 'paragraph_id': p['id'], 'quote': p['text'],
                         **({'page': p['page']} if 'page' in p else {})} for p in doc['paragraphs'][:2]]
            points = [{'text': e['quote'], 'evidence_ids': [e['id']]} for e in evidence]
            note = {'decision': 'include', 'reason': '合成资料展示了主题研究的记录与核验方法。',
                    'title': doc['title'], 'summary': points[:1], 'key_points': points[1:] or points,
                    'evidence': evidence, 'limitations': doc['limitations'], 'tags': ['fixture', '合成示例']}
            if doc.get('metadata', {}).get('user_uploaded'):
                note.update(reason='用户上传内容的确定性摘录，仅验证导入流程。', tags=['fixture', '用户导入'],
                            limitations=[*doc['limitations'], '未运行模型相关性和语义审查；摘录不证明来源事实。'])
            return {'tool': 'propose_note', 'arguments': {'candidate_id': candidate['id'],
                    'decision': 'include', 'reason': note['reason'], 'note': note}}
        reason = ('导入候选已处理完毕；结果仅验证离线流程。' if context.get('input_mode') == 'import'
                  else '合成候选已处理完毕；结果仅验证离线流程。')
        return {'tool': 'finish_run', 'arguments': {'reason': reason}}

    async def aclose(self):
        pass
