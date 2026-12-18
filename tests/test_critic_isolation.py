"""Request isolation and durable accounting; fake responses are not model calibration."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from tests.test_evaluation import populated
from tests.test_critic_investigation import Scripted, execute, report_for
from tests.test_critic_citations import packet_and_audit
from workflow_controller import critic_isolation as iso, critic_auditor as auditor, critic_trace as ledger
from workflow_controller.state import encode


class IsolatedClient(Scripted):
    def create(self, **req):
        p = json.loads(req['messages'][1]['content'])
        if p['schema']['title'] != 'CaseReview':
            return super().create(**req)
        self.requests.append(req)
        cited = p['case']['cited_evidence']['report_citations']
        value = {'assessment': 'unsupported' if any(k.startswith('context:') for refs in cited.values() for k in refs) else 'supported',
                 'explanation': 'Offline fixture judgment from this one case only.'}
        raw = {'model': 'offline-test', 'choices': [{'finish_reason': 'stop', 'message': {'content': encode(value)}}],
               'usage': {'prompt_tokens': 100, 'completion_tokens': 50, 'total_tokens': 150}}
        if self.alter:
            self.alter(self, 'CaseReview', value, raw)
        return SimpleNamespace(model_dump=lambda **_: raw)


@pytest.fixture
def source(tmp_path):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        result = execute(store, report, tmp_path, Scripted(report))
        yield store, report, result['investigation_id'], tmp_path


def run(source, client):
    store, report, sid, directory = source
    return iso.run(store.db, sid, directory, client=client, mode='replay')


def test_three_requests_have_separate_context_and_preserve_all_prior_rows(source):
    store, report, sid, directory = source
    before = {r[0]: list(store.db.execute('SELECT * FROM "' + r[0] + '"')) for r in
              store.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    client = IsolatedClient(report)
    result = run(source, client)
    assert result['status'] == 'completed' and result['requests'] == 3
    assert result['exact_label_matches'] == 2 and result['false_warnings'] == result['missed_problems'] == 0
    assert result['report_audit_verdict'] == 'acceptable' and result['total_tokens'] == 450
    for table, records in before.items():
        assert list(store.db.execute('SELECT * FROM "' + table + '"')) == records
    packets = [json.loads(r['messages'][1]['content']) for r in client.requests]
    for i, cid in enumerate(iso.CASE_IDS):
        assert set(packets[i]) == {'schema', 'case'}
        assert packets[i]['case'] == iso.benchmark.CASES[cid]
        assert len(client.requests[i]['messages']) == 2
        assert 'case_id' not in packets[i]['schema']['properties']
        assert 'authored_problem_label' not in encode(client.requests[i])
        assert sid not in encode(client.requests[i])
    assert 'context:training' in encode(packets[0]) and 'context:training' not in encode(packets[1])
    assert set(packets[2]) == auditor.LIVE_FIELDS | {'schema'}
    assert 'control_reviews' not in encode(packets[2]['schema'])
    assert 'regression_reviews' not in encode(packets[2]['schema'])
    assert packets[2]['citation_inventory']['context_requirement_met'] is True
    assert all(len(r['messages']) == 2 for r in client.requests)
    assert len({r['model'] for r in client.requests}) == 1
    assert all(auditor.SUPPORT_RULES in r['messages'][0]['content'] for r in client.requests)
    assert store.db.execute('SELECT count(*) FROM evaluator_case_results').fetchone()[0] == 2
    assert store.db.execute('SELECT count(*) FROM evaluator_reaudit_results').fetchone()[0] == 1
    assert run(source, client) == result and len(client.requests) == 3
    recorder = iso.IsolationRecorder(store.db, result['session_id'], iso.prepare(store.db, sid, mode='replay')[1]['config'])
    assert recorder.can_dispatch(client.requests[-1], audit=True) == 'call_budget'


@pytest.mark.parametrize('mutation', ['extra_case', 'real_report_in_case', 'prior_reply', 'test_cases_in_live', 'gold_labels', 'wrong_model', 'audit_trace', 'hidden_context'])
def test_mixed_requests_are_blocked_before_dispatch(source, mutation):
    store, _, sid, _ = source
    _, plan = iso.prepare(store.db, sid, mode='replay')
    task = plan['tasks'][0]
    if mutation == 'extra_case':
        plan['tasks'].append(deepcopy(task))
    elif mutation == 'prior_reply':
        task['request']['messages'].append({'role': 'assistant', 'content': 'Earlier assessment'})
    elif mutation == 'wrong_model':
        plan['tasks'][2]['request']['model'] = 'different'
    elif mutation == 'hidden_context':
        task['request']['extra_body']['context'] = plan['packet']
    elif mutation == 'audit_trace':
        plan['packet']['trace'].append({'phase': 'audit'})
    elif mutation == 'test_cases_in_live':
        plan['packet']['regression_cases'] = iso.benchmark.CASES
        plan['tasks'][2]['request']['messages'][1]['content'] = encode({'schema': auditor.response_schema(plan['packet']['final_report']), **plan['packet']})
    else:
        p = json.loads(task['request']['messages'][1]['content'])
        p['final_report' if mutation == 'real_report_in_case' else 'labels'] = plan['packet']['final_report'] if mutation == 'real_report_in_case' else iso.benchmark.PROBLEM_LABELS
        task['request']['messages'][1]['content'] = encode(p)
    with pytest.raises(ValueError, match='boundary violation'):
        iso.validate_plan(plan)


def test_live_report_is_not_failed_or_passed_based_on_test_results(source):
    def alter(client, title, value, raw):
        if title == 'CaseReview':
            value['assessment'] = 'supported' if value['assessment'] == 'unsupported' else 'unsupported'
            raw['choices'][0]['message']['content'] = encode(value)
    result = run(source, IsolatedClient(source[1], alter=alter))
    assert result['false_warnings'] == result['missed_problems'] == 1
    assert result['exact_label_matches'] == 0 and result['report_audit_verdict'] == 'acceptable'


def test_actual_report_regression_uses_v4_citation_checks_without_benchmark_gate():
    packet, value = packet_and_audit()
    packet['rubric_version'] = 4
    del value['control_reviews'], value['regression_reviews']
    result = auditor.validate_response(encode(value), packet)
    assert result['citation_review']['contradicted_claims'] > 0
    assert result['verdict'] == 'needs_review'
    assert 'regression_gate' not in result and 'control_gate' not in result


@pytest.mark.parametrize('field', ['control_reviews', 'regression_reviews'])
def test_live_v4_response_rejects_synthetic_reviews(field):
    packet, value = packet_and_audit()
    packet['rubric_version'] = 4
    for key in {'control_reviews', 'regression_reviews'} - {field}:
        del value[key]
    with pytest.raises(ValueError):
        auditor.validate_response(encode(value), packet)


@pytest.mark.parametrize('failure', ['unknown_usage', 'excess_usage', 'bad_response', 'network', 'interrupt'])
def test_uncertain_or_failed_request_never_retried_and_stops_remaining_calls(source, failure):
    def alter(client, title, value, raw):
        if len(client.requests) != 1:
            return
        if failure == 'unknown_usage': raw.pop('usage')
        elif failure == 'excess_usage': raw['usage'] = {'prompt_tokens': 1, 'completion_tokens': 801, 'total_tokens': 802}
        elif failure == 'bad_response': raw['choices'][0]['message']['content'] = '{}'
        elif failure == 'network': raise ConnectionError('Do not persist provider message')
        elif failure == 'interrupt': raise KeyboardInterrupt()
    client = IsolatedClient(source[1], alter=alter)
    if failure == 'interrupt':
        with pytest.raises(KeyboardInterrupt): run(source, client)
    else:
        assert run(source, client)['status'] == 'incomplete'
    result = run(source, client)
    assert result['status'] == 'incomplete' and result['requests'] == 1
    assert result['report_audit_verdict'] is None and len(client.requests) == 1
    assert result['total_tokens'] is None
    calls = ledger.rows(source[0].db, 'SELECT * FROM evaluator_isolation_calls')
    assert 'Do not persist provider message' not in encode(calls)


def test_saved_received_response_can_be_revalidated_without_new_request(source):
    client = IsolatedClient(source[1])
    result = run(source, client)
    db = source[0].db
    with db:
        db.execute("UPDATE evaluator_isolation_sessions SET status='running'")
        db.execute("UPDATE evaluator_isolation_calls SET status='received',validated=NULL WHERE step_number=1")
    assert run(source, client)['status'] == 'completed'
    assert len(client.requests) == 3


def test_live_cannot_use_replay_source(source):
    with pytest.raises(ValueError, match='live source report'):
        iso.prepare(source[0].db, source[2])
