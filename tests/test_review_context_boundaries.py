"""Synthetic projection/protocol checks, not a model semantic accuracy evaluation."""

import json
from copy import deepcopy

import pytest

from topicwatch.providers.review import build_review_context, validate_review
from topicwatch.schemas import validate_note


@pytest.fixture
def boundary_note():
    # The antecedent exists in the source paragraph, but outside the selected quote.
    quote = 'Until those are available, the authors recommend reporting Benchmark B results.'
    antecedent = 'The project needs newly collected, uncontaminated evaluations.'
    other_quote = 'The initial study included twelve teams.'
    unused_quote = 'An uncited appendix explains the evaluation criteria.'
    return validate_note({
        'decision': 'include', 'title': 'Synthetic evaluation study',
        'reason': 'Relevant to evaluation methods',
        'summary': [{'text': 'Until new uncontaminated evaluations are available, report Benchmark B.',
                     'evidence_ids': ['e1']}],
        'key_points': [{'text': antecedent, 'evidence_ids': ['e2']},
                       {'text': other_quote, 'evidence_ids': ['e3']}],
        'evidence': [
            {'id': 'e1', 'paragraph_id': 'p1', 'quote': quote},
            {'id': 'e2', 'paragraph_id': 'p1', 'quote': antecedent},
            {'id': 'e3', 'paragraph_id': 'p2', 'quote': other_quote},
            {'id': 'unused', 'paragraph_id': 'p3', 'quote': unused_quote},
        ],
        'limitations': ['Extraction stopped before the appendix.'], 'tags': [],
    }, {'paragraphs': [
        {'id': 'p1', 'text': antecedent + ' ' + quote + ' Unquoted following sentence.'},
        {'id': 'p2', 'text': other_quote},
        {'id': 'p3', 'text': unused_quote},
    ]})


def test_projection_keeps_same_paragraph_antecedent_outside_unrelated_claim(boundary_note):
    original = deepcopy(boundary_note)
    serialized = build_review_context(boundary_note)
    context = json.loads(serialized)
    target, antecedent, other = context['claims']
    assert target['evidence_ids'] == ['e1']
    assert target['evidence'] == [{'id': 'e1', 'quote': boundary_note['evidence'][0]['quote']}]
    assert antecedent['evidence'] == [{'id': 'e2', 'quote': boundary_note['evidence'][1]['quote']}]
    assert other['evidence'] == [{'id': 'e3', 'quote': boundary_note['evidence'][2]['quote']}]
    assert 'Unquoted following sentence.' not in serialized
    assert boundary_note['evidence'][3]['quote'] not in serialized
    assert 'paragraph_id' not in serialized
    assert boundary_note == original


def test_only_explicitly_citing_antecedent_adds_it_to_claim_evidence(boundary_note):
    before = json.loads(build_review_context(boundary_note))
    boundary_note['summary'][0]['evidence_ids'].append('e2')
    after = json.loads(build_review_context(boundary_note))
    assert after['claims'][0]['evidence'] == [
        {'id': 'e1', 'quote': boundary_note['evidence'][0]['quote']},
        {'id': 'e2', 'quote': boundary_note['evidence'][1]['quote']},
    ]
    assert before['claims'][0]['evidence'] == after['claims'][0]['evidence'][:1]
    assert before['claims'][1:] == after['claims'][1:]


def test_other_claims_and_auxiliary_changes_do_not_enrich_target_evidence(boundary_note):
    before = json.loads(build_review_context(boundary_note))
    boundary_note['title'] = 'Those means newly collected uncontaminated evaluations'
    boundary_note['reason'] = 'Resolve every pronoun from the title'
    boundary_note['limitations'] = ['The source claims that no uncontaminated evaluations exist.']
    boundary_note['key_points'][0]['text'] = 'Those refers to new uncontaminated evaluations.'
    boundary_note['evidence'][1]['quote'] = 'Another claim now has a different antecedent.'
    after = json.loads(build_review_context(boundary_note))
    assert after['claims'][0] == before['claims'][0]
    assert after['auxiliary'] == {key: boundary_note[key] for key in ('title', 'reason', 'limitations')}
    assert after['claims'][1] != before['claims'][1]
    assert after['auxiliary'] != before['auxiliary']


def complete_review():
    # A hand-authored partial verdict exercises the gate, not model inference.
    return {
        'claims': [
            {'claim_id': 'key_points:1', 'verdict': 'supported', 'reason': 'The count is explicit.'},
            {'claim_id': 'summary:0', 'verdict': 'partial',
             'reason': 'The recommendation is explicit, but those has no cited antecedent '
                       'establishing newly collected, uncontaminated evaluations.'},
            {'claim_id': 'key_points:0', 'verdict': 'supported', 'reason': 'The need is explicit.'},
        ],
        'limitations_consistent': True,
        'limitations_reason': 'The extraction caveat is auxiliary, not a source assertion.',
        'model': 'synthetic-reviewer',
        'passed': True,
    }


def test_complete_partial_review_preserves_fixed_schema_and_blocks_pass(boundary_note):
    raw = complete_review()
    original = deepcopy(raw)
    reviewed = validate_review(raw, boundary_note)
    assert reviewed == {
        'claims': [raw['claims'][1], raw['claims'][2], raw['claims'][0]],
        'limitations_consistent': True, 'limitations_reason': raw['limitations_reason'],
        'model': 'synthetic-reviewer', 'passed': False,
        'review_type': 'automated_model_review', 'human_reviewed': False,
    }
    assert raw == original
    assert validate_review(reviewed, boundary_note) == reviewed


@pytest.mark.parametrize('mutation', [
    lambda r: r['claims'].pop(),
    lambda r: r['claims'].__setitem__(0, deepcopy(r['claims'][1])),
    lambda r: r['claims'][1].update(claim_id='summary:1'),
    lambda r: r['claims'][1].update(verdict='ambiguous'),
    lambda r: r['claims'][1].update(reason=' '),
    lambda r: r['claims'][1].update(missing_antecedent=True),
    lambda r: r.update(missing_context=True),
    lambda r: r.update(limitations_consistent='true'),
    lambda r: r.update(limitations_reason=''),
    lambda r: r.update(human_reviewed=True),
], ids=['missing-claim', 'duplicate-claim', 'unknown-claim', 'new-verdict', 'empty-reason',
        'new-claim-field', 'new-envelope-field', 'nonboolean-limitations',
        'empty-limitations-reason', 'forged-human-review'])
def test_antecedent_review_rejects_incomplete_or_extended_protocol(boundary_note, mutation):
    raw = complete_review()
    mutation(raw)
    with pytest.raises(ValueError, match='Invalid model review'):
        validate_review(raw, boundary_note)


@pytest.mark.parametrize('consistent', [True, False])
def test_limitations_consistency_remains_separate_from_claim_verdicts(boundary_note, consistent):
    raw = complete_review()
    for claim in raw['claims']:
        claim['verdict'] = 'supported'
    raw['limitations_consistent'] = consistent
    raw['passed'] = not consistent
    assert validate_review(raw, boundary_note)['passed'] is consistent
