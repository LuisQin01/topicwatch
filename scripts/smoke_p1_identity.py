"""固定合成资料、真实模型关系回放；非真实网页采集或通用准确率。

运行：env -u PYTHONPATH uv run python scripts/smoke_p1_identity.py
每次新建独立 data/p1-identity-*；expected 在请求前写入，失败结果也保留。
"""
import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from itertools import combinations
from pathlib import Path
from uuid import uuid4

from topicwatch.config import PROJECT_ROOT, Settings
from topicwatch.library_tools import LibraryTools
from topicwatch.providers.live import LiveProvider
from topicwatch.providers.protocol import redact
from topicwatch.store import Store

# Frozen synthetic cases. Expected labels are never sent to the model.
CASES = [
    {'key': 'robot_original', 'url': 'https://lab.example.org/papers/ql17-v1',
     'title': '青鹭：多传感器机器人校准', 'author': '林甲、周乙', 'work_id': 'QL-17',
     'body': '林甲与周乙的青鹭项目，作品编号QL-17，第一版研究报告。该作品提出三阶段交叉校准协议，'
             '使用17个传感器，在石桥机器人数据集的43条轨迹上测得漂移中位数0.37厘米。'},
    {'key': 'robot_restatement', 'url': 'https://news.example.net/research/blue-heron',
     'title': '解读青鹭第二版：校准实验与新增附录', 'author': '科普编辑陈丙', 'work_id': 'QL-17',
     'body': '本文专门转述林甲、周乙的青鹭项目第二版，原作品编号仍为QL-17，并非独立新研究。'
             '第二版沿用17个传感器、三阶段交叉校准和石桥数据集43条轨迹，漂移中位数仍为0.37厘米；'
             '相较第一版只新增传感器故障附录。本页作者陈丙是解读编辑，不是原论文作者。'},
    {'key': 'retrieval_sparse', 'url': 'https://papers.example.org/sparse-11',
     'title': '中文问答的稀疏检索研究', 'author': '张丁', 'work_id': 'SP-11',
     'body': '张丁的独立论文SP-11研究中文问答文档检索，使用稀疏词项匹配，在问答集春雨上测试召回。'
             '本研究不使用稠密向量，论文作者与作品号独立于其他检索研究。'},
    {'key': 'retrieval_dense', 'url': 'https://papers.example.net/dense-82',
     'title': '向量索引如何支持中文问答', 'author': '王戊', 'work_id': 'DN-82',
     'body': '王戊的独立论文DN-82研究中文问答文档检索，使用稠密向量和近邻索引，在问答集秋水上测试延迟。'
             '这是另一项独立研究，不是SP-11的版本、转载或转述。'},
    {'key': 'same_title_ocean', 'url': 'https://ocean.example.org/echo',
     'title': '回声', 'author': '海洋声学组', 'work_id': 'OC-5',
     'body': '海洋声学组的论文《回声》，编号OC-5，分析鲸类声波在深海水层的传播与衰减，'
             '采集南海水听器频谱，研究温跃层折射。'},
    {'key': 'same_title_poetry', 'url': 'https://poems.example.net/echo',
     'title': '回声', 'author': '诗人许己', 'work_id': 'PO-6',
     'body': '诗人许己创作的诗集《回声》，编号PO-6，以故乡和童年为题材，由二十首自由诗组成。'
             '这是文学作品，不涉及海洋声学研究。'},
    {'key': 'unrelated', 'url': 'https://food.example.org/bread',
     'title': '面包酵母培养记录', 'author': '烘焙小组', 'work_id': 'BR-9',
     'body': '烘焙小组的BR-9实验记录讨论面包酵母培养，比较不同面粉和发酵温度，观察面团体积变化。'},
]
EXPECTED_GROUPS = [
    {'relation': 'same_work', 'members': ['robot_original', 'robot_restatement']},
    {'relation': 'related_topic', 'members': ['retrieval_sparse', 'retrieval_dense']},
]


def save_new(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write('\n')


def archive_case(store, topic, case):
    run = store.create_run(topic, 'fixture')
    store.update_run(run['id'], status='running')
    store.add_candidate(run['id'], {'url': case['url'], 'title': case['title']}, 'synthetic_input', case['key'])
    candidate = store.list_candidates(run['id'])[0]
    store.update_candidate(run['id'], candidate['id'], read_status='read', document={
        'url': case['url'], 'final_url': case['url'], 'body': case['body'],
        'paragraphs': [{'id': 'p1', 'text': case['body']}],
        'metadata': {'author': case['author'], 'work_id': case['work_id'],
                     'extractor_version': 'synthetic_input'},
    })
    note = {'title': case['title'], 'decision': 'include', 'reason': 'Synthetic replay input',
            'summary': [{'text': case['body'], 'evidence_ids': ['e1']}],
            'key_points': [{'text': case['body'], 'evidence_ids': ['e1']}],
            'evidence': [{'id': 'e1', 'paragraph_id': 'p1', 'quote': case['body']}],
            'limitations': ['synthetic_input; not fetched from these URLs'], 'tags': []}
    store.archive(run['id'], candidate['id'], note)
    store.update_run(run['id'], status='completed')
    return next(d for d in store.list_documents(topic) if d['canonical_url'] == case['url'])


class RecordedLiveProvider(LiveProvider):
    """Recording only: production HTTP and response parsing, no answer replacement."""
    def __init__(self, settings, root):
        super().__init__(settings)
        self.root = root
        self.secrets = (settings.llm_api_key, settings.search_api_key)
        self.attempts = 0
        self.successes = 0

    async def _post_json(self, url, key, payload):
        self.attempts += 1
        save_new(self.root / 'request.json', redact(payload, self.secrets))
        response = await super()._post_json(url, key, payload)
        self.successes += 1
        save_new(self.root / 'response.json', redact(response, self.secrets))
        return response


def pair_relations(groups):
    return {tuple(sorted(pair)): group['relation'] for group in groups
            for pair in combinations(group['members'], 2)}


async def main():
    base = Settings.from_env()
    stamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex[:8]
    root = PROJECT_ROOT / 'data' / ('p1-identity-' + stamp)
    output = PROJECT_ROOT / 'verification' / ('p1-identity-' + stamp + '.json')
    root.mkdir(parents=True, exist_ok=False)
    expected = {'input_provenance': 'synthetic_input', 'inference_provenance': 'live_inference',
                'cases': CASES, 'groups': EXPECTED_GROUPS,
                'ungrouped': ['same_title_ocean', 'same_title_poetry', 'unrelated'],
                'evaluation': 'Exact group membership/relation plus all unordered document pairs; absent pair means ungrouped.'}
    save_new(root / 'expected.json', expected)
    report = {'input_provenance': 'synthetic_input', 'inference_provenance': 'live_inference',
              'data_dir': str(root), 'expected_path': str(root / 'expected.json'),
              'expected_sha256': hashlib.sha256((root / 'expected.json').read_bytes()).hexdigest(),
              'script_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'model': base.llm_model, 'acceptance_passed': False,
              'limitation': '固定合成小样本真实推理；不证明真实网页去重准确率，不自动合并原件。'}
    provider = None
    try:
        settings = replace(base, mode='live', data_dir=root)
        settings.validate_live()
        store = Store(root)
        topic = store.create_topic({'title': 'P1 作品身份固定回放', 'description': '合成归档与真实模型关系候选评估'})['id']
        documents = {case['key']: archive_case(store, topic, case) for case in CASES}
        reverse = {doc['id']: key for key, doc in documents.items()}
        before = store.list_documents(topic)
        originals = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                     for directory in ('sources', 'topics') for p in (root / directory).rglob('*') if p.is_file()}
        save_new(root / 'archive-before.json', {'documents': documents, 'file_hashes': originals})
        provider = RecordedLiveProvider(settings, root)
        tools = LibraryTools(store, settings)
        result = await tools.cluster(topic, provider=provider)
        actual = [{'relation': group['relation'], 'members': sorted(reverse[i] for i in group['document_ids'])}
                  for group in result['groups']]
        predicted, wanted = pair_relations(actual), pair_relations(EXPECTED_GROUPS)
        evaluation = [{'members': list(pair), 'expected': wanted.get(pair, 'ungrouped'),
                       'actual': predicted.get(pair, 'ungrouped'),
                       'passed': wanted.get(pair) == predicted.get(pair)}
                      for pair in combinations(sorted(documents), 2)]
        canon = lambda groups: sorted((g['relation'], tuple(sorted(g['members']))) for g in groups)
        checks = {
            'completed': result['status'] == 'completed',
            'live_single_request': provider.attempts == provider.successes == result['model_calls'] == 1,
            'budget': result['timeout_seconds'] == 45 and result['max_documents'] == 20
                      and result['max_model_calls'] == 1 and result['context_chars'] <= 48000,
            'exact_groups': canon(actual) == canon(EXPECTED_GROUPS),
            'all_pairs_match': all(item['passed'] for item in evaluation),
            'candidate_only': result.get('relation_status') == 'candidate',
            'persistent_readback': LibraryTools(Store(root), settings).get_clusters(topic) == result,
            'documents_unchanged': store.list_documents(topic) == before,
            'original_files_unchanged': bool(originals) and all(
                hashlib.sha256((root / p).read_bytes()).hexdigest() == digest for p, digest in originals.items()),
        }
        report.update(topic_id=topic, actual=result, actual_groups=actual, expected_groups=EXPECTED_GROUPS,
                      pair_evaluation=evaluation, pair_count=len(evaluation),
                      pairs_passed=sum(item['passed'] for item in evaluation), checks=checks,
                      acceptance_passed=all(checks.values()))
    except Exception as exc:  # noqa: BLE001 -- preserve safe failure evidence, not provider payloads
        report['error_type'] = type(exc).__name__
    finally:
        if provider:
            report.update(model_http_attempts=provider.attempts, model_http_successes=provider.successes)
            await provider.aclose()
        report = redact(report, (base.llm_api_key, base.search_api_key))
        save_new(output, report)
        save_new(root / 'actual-evaluation.json', report)
    print(json.dumps({'output': str(output), 'data_dir': str(root),
                      'acceptance_passed': report['acceptance_passed'],
                      'checks': report.get('checks'), 'error_type': report.get('error_type')}, ensure_ascii=False))
    return 0 if report['acceptance_passed'] else 1


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
