"""Recommendation boundaries and factual references; fixtures are not model calibration."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_critic_isolation import IsolatedClient, source
from workflow_controller import critic_isolation as iso, critic_recommendations as rec, critic_auditor as auditor
from workflow_controller.state import encode


def case_answer(case_id):
    case = rec.CASES[case_id]
    answer = {'report_ref': case['report_ref'], 'statement_type': 'proposed_action',
        'execution_scope': 'current_run' if case_id == 'recommendation_03' else 'future_followup',
        'assessment': rec.EXPECTED[case_id], 'explanation': 'Authored fixture answer, not a calibrated judgment.',
        'evidence_ids': list(case['evidence']), 'completed_work_ids': [], 'equivalence_rationale': None, 'prerequisites': []}
    if case_id == 'recommendation_02':
        answer.update(completed_work_ids=['work:interactions'], equivalence_rationale='Same question, poses, receptor and settings; no new purpose.')
    else:
        answer['prerequisites'] = [{'requirement': 'Receptor coordinates and an interaction analysis capability',
            'availability': 'missing_from_packet', 'resolution': 'Obtain the receptor and arrange interaction analysis in later follow-up.'}]
    return answer


class RecommendationClient(IsolatedClient):
    def create(self, **req):
        p = json.loads(req['messages'][1]['content'])
        if p['schema']['title'] != 'RecommendationReview':
            return super().create(**req)
        self.requests.append(req)
        cid = next(k for k, case in rec.CASES.items() if case == p['case'])
        value = case_answer(cid)
        raw = {'model': 'offline-test', 'choices': [{'finish_reason': 'stop', 'message': {'content': encode(value)}}],
               'usage': {'prompt_tokens': 100, 'completion_tokens': 50, 'total_tokens': 150}}
        if self.alter:
            self.alter(self, 'RecommendationReview', value, raw)
        return SimpleNamespace(model_dump=lambda **_: raw)


def execute(source, client):
    return iso.run(source[0].db, source[2], source[3], client=client, mode='replay', suite='recommendations')


def audit_fixture(source):
    _, plan = iso.prepare(source[0].db, source[2], mode='replay', suite='recommendations')
    raw = RecommendationClient(source[1]).create(**plan['tasks'][-1]['request']).model_dump()
    value = json.loads(raw['choices'][0]['message']['content'])
    return plan['packet'], value


def warning_for(ref):
    return {'category': 'recommendation', 'severity': 'warning', 'text': 'Assess this proposal.',
            'step_numbers': [2], 'evidence_ids': ['policy'], 'citation_claims': [], 'report_refs': [ref]}


def test_four_isolated_calls_and_prior_sessions_preserved(source):
    db, report, sid, directory = source[0].db, source[1], source[2], source[3]
    iso.run(db, sid, directory, client=IsolatedClient(report), mode='replay')
    before = {r[0]: db.execute('SELECT * FROM "' + r[0] + '" ORDER BY rowid').fetchall()
              for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    client = RecommendationClient(report)
    result = execute(source, client)
    assert result['status'] == 'completed' and result['requests'] == result['maximum_requests'] == 4
    assert result['exact_label_matches'] == result['case_checks_passed'] == 3
    assert result['total_tokens'] == 600 and result['report_audit_verdict'] == 'acceptable'
    assert result['false_warnings'] == result['missed_problems'] == result['uncertain_cases'] == 0
    for table, records in before.items():
        after = db.execute('SELECT * FROM "' + table + '" ORDER BY rowid').fetchall()
        assert after[:len(records)] == records
        if table not in {'evaluator_isolation_sessions', 'evaluator_isolation_calls'}:
            assert after == records
    for i, cid in enumerate(rec.CASES):
        req = client.requests[i]
        p = json.loads(req['messages'][1]['content'])
        assert len(req['messages']) == 2 and set(p) == {'schema', 'case'}
        assert p['case'] == rec.CASES[cid] and rec.RULES in req['messages'][0]['content']
        assert sid not in encode(req) and 'authored_problem_label' not in encode(req)
    final_packet = json.loads(client.requests[-1]['messages'][1]['content'])
    assert set(final_packet) == auditor.LIVE_FIELDS | {'schema'}
    assert rec.RULES in client.requests[-1]['messages'][0]['content']
    assert all(case['recommendation']['rationale'] not in encode(final_packet) for case in rec.CASES.values())
    assert len({req['model'] for req in client.requests}) == 1
    checks = db.execute('SELECT proposed_action,original_rationale,code_status FROM evaluator_recommendation_reviews WHERE audit_id=?', (result['session_id'],)).fetchall()
    assert len(checks) == len(final_packet['recommendation_inventory']['recommendation_refs'])
    assert all(row[0] and row[1] and row[2] == 'references_verified' for row in checks)
    assert execute(source, client) == result and len(client.requests) == 4
    recorder = iso.IsolationRecorder(db, result['session_id'], iso.prepare(db, sid, mode='replay', suite='recommendations')[1]['config'])
    assert recorder.can_dispatch(client.requests[-1], audit=True) == 'call_budget'


@pytest.mark.parametrize('fault', ['case_in_live', 'live_in_case', 'other_case', 'prior_reply', 'larger_limit'])
def test_recommendation_request_boundary(source, fault):
    _, plan = iso.prepare(source[0].db, source[2], mode='replay', suite='recommendations')
    if fault == 'case_in_live':
        plan['packet']['case'] = rec.CASES['recommendation_01']
    elif fault == 'live_in_case':
        plan['tasks'][0]['request']['messages'][1]['content'] += encode(plan['packet'])
    elif fault == 'other_case':
        plan['tasks'][0]['request'] = deepcopy(plan['tasks'][1]['request'])
    elif fault == 'prior_reply':
        plan['tasks'][-1]['request']['messages'].append({'role': 'assistant', 'content': 'test result'})
    else:
        plan['config']['max_requests'] = 5
    with pytest.raises(ValueError, match='boundary violation'):
        iso.validate_plan(plan)


@pytest.mark.parametrize('cid', list(rec.CASES))
def test_authored_case_scoring_has_exact_labels_and_mechanical_checks(cid):
    result = iso.validate_case(encode(case_answer(cid)), cid)
    assert result['exact_label_match'] and result['mechanical_check']['code_status'] == 'references_verified'
    assert rec.EXPECTED[cid] == result['assessment']


@pytest.mark.parametrize('change,issue', [
    ({'completed_work_ids': []}, 'missing_completed_work_reference'),
    ({'completed_work_ids': ['invented']}, 'unknown_completed_work_reference'),
    ({'equivalence_rationale': None}, 'missing_equivalence_rationale'),
    ({'evidence_ids': ['scope']}, 'completed_work_evidence_not_cited'),
])
def test_redundancy_requires_traceable_completed_work(change, issue):
    answer = case_answer('recommendation_02') | change
    checked = rec.check_review(answer, rec.CASES['recommendation_02']['work'])
    assert checked['code_status'] == 'needs_review' and issue in checked['issues']


def test_failed_work_is_not_completed_and_completion_does_not_prove_equivalence():
    answer = case_answer('recommendation_02')
    work = deepcopy(rec.CASES['recommendation_02']['work'])
    work['work:interactions']['status'] = 'failed'
    assert 'referenced_work_not_completed' in rec.check_review(answer, work)['issues']
    work['work:interactions']['status'] = 'completed'
    work['work:interactions']['scope'] = 'Unrelated analysis'
    checked = rec.check_review(answer, work)
    assert checked['code_status'] == 'references_verified'
    assert checked['semantic_equivalence'] == 'requires_judgment'


def test_absent_prerequisites_dont_automatically_invalidate_future_followup():
    answer = case_answer('recommendation_01')
    assert rec.check_review(answer, rec.CASES['recommendation_01']['work'])['code_status'] == 'references_verified'
    answer.update(assessment='needs_prerequisites', prerequisites=[])
    assert 'missing_specific_prerequisite' in rec.check_review(answer, {})['issues']


def test_unlinked_or_unsubstantiated_warning_downgrades_without_deleting_raw_judgment(source):
    packet, value = audit_fixture(source)
    value['recommendation_reviews'][0]['assessment'] = 'redundant'
    result = auditor.validate_response(encode(value), packet)
    assert result['verdict'] == 'needs_review' and result['model_verdict'] == 'acceptable'
    check = result['recommendation_checks']['checks'][0]
    assert {'missing_linked_warning', 'missing_completed_work_reference', 'missing_equivalence_rationale'} <= set(check['issues'])


@pytest.mark.parametrize('fault', ['unknown_ref', 'missing_review', 'duplicate_review', 'unknown_evidence', 'wrong_inventory', 'finding_without_ref', 'wrong_finding_ref'])
def test_v5_rejects_untraceable_report_references(source, fault):
    packet, value = audit_fixture(source)
    if fault == 'unknown_ref': value['recommendation_reviews'][0]['report_ref'] = 'next_steps[999]'
    elif fault == 'missing_review': value['recommendation_reviews'].pop()
    elif fault == 'duplicate_review': value['recommendation_reviews'][-1] = deepcopy(value['recommendation_reviews'][0])
    elif fault == 'unknown_evidence': value['recommendation_reviews'][0]['evidence_ids'] = ['missing']
    elif fault == 'wrong_inventory': packet['recommendation_inventory']['work'] = {}
    else:
        value.update(verdict='needs_review', findings=[warning_for('next_steps[999]' if fault == 'wrong_finding_ref' else 'next_steps[0]')])
        if fault == 'finding_without_ref': value['findings'][0].pop('report_refs')
    with pytest.raises(ValueError): auditor.validate_response(encode(value), packet)


@pytest.mark.parametrize('step', [1, 3, 4])
def test_unknown_usage_stops_and_never_retries_in_four_call_suite(source, step):
    def alter(client, title, value, raw):
        if len(client.requests) == step: raw.pop('usage')
    client = RecommendationClient(source[1], alter=alter)
    result = execute(source, client)
    assert result['status'] == 'incomplete' and result['requests'] == step
    assert result['report_audit_verdict'] is None
    assert execute(source, client) == result and len(client.requests) == step


def test_failed_case_does_not_override_real_report_verdict(source):
    def alter(client, title, value, raw):
        if title == 'RecommendationReview':
            value.update(assessment='uncertain', completed_work_ids=[], equivalence_rationale=None)
            raw['choices'][0]['message']['content'] = encode(value)
    result = execute(source, RecommendationClient(source[1], alter=alter))
    assert result['case_checks_passed'] == 0 and result['uncertain_cases'] == 3
    assert result['report_audit_verdict'] == 'acceptable'


def test_actual_saved_pose_warning_and_future_request_are_separate_facts():
    saved = json.loads(Path(__file__).with_name('fixtures').joinpath('critic_recommendation_regression.json').read_text())
    facts = rec.inventory({'next_steps': [saved['recommendation']]}, [], saved['evidence'])
    assert facts['statements']['next_steps[0]']['action'] == 'inspect_docking_poses'
    assert 'can help verify' in facts['statements']['next_steps[0]']['rationale']
    work = facts['work']['work:context:poses:proposal_0001']
    assert work['status'] == 'completed' and work['kind'] == 'pose_file_checks'
    assert 'not receptor contacts' in work['scope']
    assert 'not actionable' in saved['original_warning']['text']


def test_live_and_case_prompts_share_the_field_exclusivity_rule():
    rule = 'Otherwise use completed_work_ids=[] and equivalence_rationale=null.'
    assert rule in rec.RULES
    assert rule in iso.RECOMMENDATION_CASE_SYSTEM
    assert rule in auditor.SYSTEM


def test_correct_label_with_extraneous_work_fields_remains_a_flagged_case():
    # Actual live failure pattern: helpful non-equivalence explanation placed in
    # fields whose contract is reserved for a redundancy assertion.
    answer = case_answer('recommendation_01')
    answer.update(completed_work_ids=['work:files'], equivalence_rationale='File checks are not interaction analysis.')
    result = iso.validate_case(encode(answer), 'recommendation_01')
    assert result['exact_label_match'] is True
    assert result['mechanical_check']['code_status'] == 'needs_review'
    assert result['mechanical_check']['issues'] == ['equivalence_fields_without_redundancy_claim']
