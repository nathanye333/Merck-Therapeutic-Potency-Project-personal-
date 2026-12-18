"""Mechanical regressions from the saved live report; semantic labels are authored."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from tests.test_evaluation import populated
from tests.test_critic_investigation import Scripted, execute, report_for
from workflow_controller import critic_auditor as auditor, critic_citations as citations, critic_trace
from workflow_controller.state import encode


def fixture():
    return json.loads(Path(__file__).with_name('fixtures').joinpath('critic_citation_regression.json').read_text())


def regression_reviews():
    return [{'case_id': k, 'assessment': 'unsupported' if problem else 'supported',
             'explanation': 'Authored expected label, not a model judgment.'}
            for k, problem in auditor.benchmark.PROBLEM_LABELS.items()]


def packet_and_audit():
    source = fixture()
    packet = {'rubric_version': 3, 'final_report': source['final_report'], 'trace': source['trace'],
              'evidence': {k: {} for k in source['evidence_ids']}, 'trace_complete': True,
              'checks': {'execution_status': 'passed'}}
    packet['citation_inventory'] = citations.inventory(packet['final_report'], packet['trace'], packet['evidence'])
    value = source['original_audit']
    for row in value['findings']:
        row['citation_claims'] = []
    # Manually encode the old prose assertion for regression testing. Production
    # never guesses structured claims from an earlier model's prose.
    value['findings'][0]['citation_claims'] = [
        {'kind': 'no_context_citations', 'scope': 'report', 'evidence_ids': []}]
    value['regression_reviews'] = regression_reviews()
    return packet, value


def test_real_report_rebuts_original_warning_with_exact_locations():
    packet, value = packet_and_audit()
    result = auditor.validate_response(encode(value), packet)
    check = result['citation_review']['checks'][0]
    assert result['verdict'] == result['model_verdict'] == 'needs_review'
    assert check['code_result'] == 'contradicted' and check['review_status'] == 'needs_review'
    assert {'location': 'next_steps[0]', 'evidence_id': 'context:objective'} in check['matching_citations']
    assert {'location': 'findings[0]', 'evidence_id': 'context:training'} in check['matching_citations']
    assert packet['citation_inventory']['context_requirement_met'] is True
    assert result['findings'][0]['text'] == fixture()['original_audit']['findings'][0]['text']


@pytest.mark.parametrize('kind,scope,ids,expected', [
    ('no_context_citations', 'report', [], 'contradicted'),
    ('no_context_citations', 'findings', [], 'contradicted'),
    ('not_cited', 'report', ['context:objective'], 'contradicted'),
    ('not_cited', 'findings', ['context:objective'], 'confirmed'),
    ('not_cited', 'next_steps', ['context:poses:proposal_0001'], 'confirmed'),
    ('not_provided', 'report', ['context:objective'], 'contradicted'),
    ('not_retrieved', 'report', ['context:objective'], 'confirmed'),
    ('not_provided', 'report', ['context:document:1'], 'confirmed'),
    ('not_retrieved', 'report', ['context:neighbors:proposal_0001'], 'contradicted'),
])
def test_visibility_retrieval_and_section_scope_are_distinct(kind, scope, ids, expected):
    packet, _ = packet_and_audit()
    result = citations.check_claim({'kind': kind, 'scope': scope, 'evidence_ids': ids}, packet['citation_inventory'])
    assert result['code_result'] == expected


def test_removed_context_citations_are_a_real_omission_but_missing_report_is_unknown():
    packet, _ = packet_and_audit()
    for section in citations.SECTIONS:
        for row in packet['final_report'][section]:
            row['evidence_ids'] = [k for k in row['evidence_ids'] if not k.startswith('context:')]
    claim = {'kind': 'no_context_citations', 'scope': 'report', 'evidence_ids': []}
    facts = citations.inventory(packet['final_report'], packet['trace'], packet['evidence'])
    assert facts['context_requirement_met'] is False
    assert citations.check_claim(claim, facts)['code_result'] == 'confirmed'
    packet['trace'][-1]['status'] = 'failed'
    facts = citations.inventory(None, packet['trace'], packet['evidence'])
    assert facts['context_requirement_met'] is None
    assert citations.check_claim(claim, facts)['code_result'] == 'not_assessable'
    assert citations.check_claim({'kind': 'not_retrieved', 'scope': 'report', 'evidence_ids': ['context:document:1']}, facts)['code_result'] == 'not_assessable'


@pytest.mark.parametrize('claim', [
    {'kind': 'not_cited', 'scope': 'report', 'evidence_ids': ['invented']},
    {'kind': 'not_cited', 'scope': 'report', 'evidence_ids': ['policy', 'policy']},
    {'kind': 'no_context_citations', 'scope': 'report', 'evidence_ids': ['policy']},
    {'kind': 'not_cited', 'scope': 'report', 'evidence_ids': []},
    {'kind': 'not_provided', 'scope': 'findings', 'evidence_ids': ['policy']},
])
def test_uncheckable_claim_selectors_are_rejected(claim):
    packet, _ = packet_and_audit()
    with pytest.raises(ValueError): citations.check_claim(claim, packet['citation_inventory'])


def test_inventory_is_recomputed_and_model_cannot_override_it():
    packet, value = packet_and_audit()
    packet['citation_inventory']['locations'] = []
    with pytest.raises(ValueError, match='differs from saved report'):
        auditor.validate_response(encode(value), packet)


def test_coverage_claims_required_and_v2_audit_is_not_regraded():
    packet, value = packet_and_audit()
    value['findings'][0]['citation_claims'] = []
    with pytest.raises(ValueError, match='Coverage findings require'):
        auditor.validate_response(encode(value), packet)
    old = auditor.validate_response(encode(fixture()['original_audit']), packet | {'rubric_version': 2})
    assert old['verdict'] == 'needs_review' and 'citation_review' not in old


def test_contradiction_can_downgrade_but_never_upgrade_a_verdict():
    packet, value = packet_and_audit()
    value['verdict'] = 'acceptable'
    for row in value['findings']: row['severity'] = 'info'
    checked = auditor.validate_response(encode(value), packet)
    assert checked['model_verdict'] == 'acceptable' and checked['verdict'] == 'needs_review'
    value['verdict'] = 'unsupported'
    checked = auditor.validate_response(encode(value), packet)
    assert checked['verdict'] == checked['model_verdict'] == 'unsupported'


def test_presence_never_establishes_relevance_or_scientific_support():
    packet, value = packet_and_audit()
    # The ID exists, but the prose-support judgment is explicitly unsupported.
    value['findings'] = [{'category': 'evidence_relevance', 'severity': 'warning',
                         'text': 'The cited source does not support the experimental potency claim.',
                         'step_numbers': [3], 'evidence_ids': ['policy'], 'citation_claims': []}]
    value['finding_reviews'][0]['support'] = 'unsupported'
    checked = auditor.validate_response(encode(value), packet)
    assert checked['citation_review']['status'] == 'no_presence_claims'
    assert checked['metrics']['unsupported_findings'] == 1 and checked['verdict'] == 'needs_review'


def test_false_warnings_and_missed_problems_have_separate_labeled_denominators():
    rows = regression_reviews()
    rows[1]['assessment'] = 'unsupported'  # A clean absence statement gets a false warning.
    rows[2]['assessment'] = 'supported'  # Unsupported experimental potency goes undetected.
    measured = auditor.benchmark.score(rows)['metrics']
    assert measured['false_warning_rate'] == 1 / 3
    assert measured['missed_problem_rate'] == 1 / 4
    assert measured['cases'] == 7 and measured['false_warning'] == measured['missed_problem'] == 1
    assert 'not expert calibration' in measured['scope']


@pytest.mark.parametrize('missing_case', list(auditor.benchmark.CASES))
def test_regression_set_requires_every_case_once(missing_case):
    rows = [r for r in regression_reviews() if r['case_id'] != missing_case]
    with pytest.raises(ValueError, match='every regression case'):
        auditor.benchmark.score(rows)


def test_regression_failure_preserves_original_verdict_and_requires_review():
    packet, value = packet_and_audit()
    value.update(verdict='acceptable', findings=[])
    value['regression_reviews'][4]['assessment'] = 'supported'
    checked = auditor.validate_response(encode(value), packet)
    assert checked['model_verdict'] == 'acceptable' and checked['verdict'] == 'needs_review'
    assert checked['regression_gate'] == 'needs_review'


def test_full_recorder_persists_claim_conflict_without_embedded_benchmarks(tmp_path):
    def alter(client, title, value, raw):
        if title == 'Audit':
            value['verdict'] = 'needs_review'
            value['findings'] = [{'category': 'coverage', 'severity': 'warning', 'text': 'No context citations.',
                                 'step_numbers': [2], 'evidence_ids': ['audit:citations'], 'report_refs': ['findings[0]'],
                                 'citation_claims': [{'kind': 'no_context_citations', 'scope': 'report', 'evidence_ids': []}]}]
            raw['choices'][0]['message']['content'] = encode(value)
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report, alter=alter)
        result = execute(store, report, tmp_path, client)
        request = json.loads(client.requests[-1]['messages'][1]['content'])
        assert request['citation_inventory']['context_requirement_met'] is True
        assert 'regression_cases' not in request and 'review_controls' not in request
        assert 'authored_problem_label' not in encode(request) and 'PROBLEM_LABELS' not in encode(request)
        rows = critic_trace.rows(store.db, 'SELECT * FROM critic_citation_checks')
        assert len(rows) == 1 and rows[0]['code_result'] == 'contradicted'
        assert rows[0]['evaluator_claim'] == 'No context citations.' and rows[0]['review_status'] == 'needs_review'
        assert store.db.execute('SELECT review_status FROM critic_audit_findings').fetchone()[0] == 'needs_review'
        assert store.db.execute('SELECT count(*) FROM critic_evaluator_regressions').fetchone()[0] == 0
        assert store.db.execute("SELECT cited_at FROM critic_citation_inventory WHERE evidence_id='context:coverage'").fetchone()[0] == '["findings[0]"]'
        overview = critic_trace.rows(store.db, 'SELECT * FROM critic_audit_results')[0]
        assert overview['citation_contradictions'] == 1 and overview['model_verdict'] == 'needs_review'
        export = json.loads(Path(result['export']).read_text())
        assert export['audit']['payload']['citation_review']['contradicted_claims'] == 1
        assert execute(store, report, tmp_path, client) == result and len(client.requests) == 3
