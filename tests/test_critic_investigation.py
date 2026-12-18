"""Offline process/recovery fixtures, not expert calibration of the Evaluator."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from tests.test_evaluation import populated, valid_response
from workflow_controller import critic_auditor, critic_investigation as ci, critic_tools as ct, critic_trace
from workflow_controller.critic import evidence_for
from workflow_controller.critic_context import collect, settings as context_settings
from workflow_controller.evaluation import RoundEvaluator, build_evaluator
from workflow_controller.state import digest, encode


def report_for(store, directory):
    report = RoundEvaluator().run(store.db, 1, directory)
    context = collect(store.db, report, directory, context_settings({}))
    # Explicit fixture evidence for exercising retrieval; no model/data lookup.
    for key in ('context:neighbors:proposal_0001', 'context:document:1', 'context:training'):
        value = {'fixture': True, 'interpretation': 'Synthetic test evidence; not scientific results.'}
        context['evidence'][key] = {'source': 'test fixture', 'data': value, 'source_snapshot_sha256': digest(value)}
    return report | {'critic_context': context}


def hop(tool=None, row=None):
    return {'action': 'retrieve' if tool else 'finalize', 'question': 'What saved evidence addresses this uncertainty?',
            'observations': [], 'tool': tool, 'row_id': row, 'round_id': None}


def scientific_checks():
    return {k: {'assessment':'no_issue_found', 'explanation':'Fixture review only, not model calibration.', 'evidence_ids':['policy']}
            for k in ('potency','experimental_evidence','synthesis','uncertainty')}


def control_reviews():
    return [{'case_id':k, 'assessment':v, 'explanation':'Authored fixture label, not a model judgment.', 'evidence_ids':['policy']}
            for k, v in critic_auditor.CONTROL_EXPECTATIONS.items()]


class Scripted:
    def __init__(self, report, decisions=(), alter=None):
        self.report, self.decisions, self.alter = report, list(decisions), alter
        self.requests = []
        self.chat = SimpleNamespace(completions=self)

    def create(self, **req):
        self.requests.append(req)
        p = json.loads(req['messages'][1]['content'])
        title = p['schema']['title']
        if title == 'Hop':
            value = self.decisions.pop(0) if self.decisions else hop()
        elif title == 'Critique':
            value = valid_response(self.report)
            value['findings'][0]['evidence_ids'].append('context:coverage')
        else:
            value = {'verdict': 'acceptable' if p['checks']['execution_status'] == 'passed' else 'incomplete',
                     'summary': 'Fixture review, not human calibration.', 'findings': [],
                     'scientific_checks': scientific_checks(),
                     'finding_reviews': [{'finding_index': i, 'support': 'supported', 'statement_type': 'interpretation',
                                          'explanation': 'The policy explicitly limits interpretation.',
                                          'evidence_ids': ['policy']}
                                         for i, _ in enumerate((p['final_report'] or {}).get('findings', []))]}
            value['recommendation_reviews'] = [
                {'report_ref': ref, 'statement_type': 'proposed_action', 'execution_scope': 'future_followup',
                 'assessment': 'useful', 'explanation': 'Offline fixture review.', 'evidence_ids': ['policy'],
                 'completed_work_ids': [], 'equivalence_rationale': None, 'prerequisites': []}
                for ref in p['recommendation_inventory']['recommendation_refs']]
        raw = {'model': 'Qwen/Qwen3.8-27B', 'choices': [{'finish_reason': 'stop', 'message': {'content': encode(value)}}],
               'usage': {'prompt_tokens': 100, 'completion_tokens': 50, 'total_tokens': 150}}
        if self.alter:
            self.alter(self, title, value, raw)
        return SimpleNamespace(model_dump=lambda **_: raw)


def execute(store, report, directory, client, config=None):
    return ci.run(store.db, report, directory, config=config or {},
                  critic_settings={'model': 'qwen3-small', 'max_output_tokens': 6000}, client=client, mode='replay')


def audit_packet(report):
    final = valid_response(report)
    return {'rubric_version': 2, 'evidence': evidence_for(report), 'final_report': final,
            'trace': [{'step_number': 1, 'phase': 'final', 'visible_evidence_ids': list(evidence_for(report))}],
            'trace_complete': True, 'checks': {'execution_status': 'passed'}}


def test_four_hops_final_audit_and_cache_leave_science_unchanged(tmp_path):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        before = {t: list(store.db.execute('SELECT * FROM ' + t)) for t in ('attempts', 'molecules', 'stages', 'rounds')}
        decisions = [hop('training_neighbors', 'proposal_0001'), hop('designer', 'proposal_0001'),
                     hop('docking_artifacts', 'proposal_0001'), hop('project_documents')]
        client = Scripted(report, decisions)
        result = execute(store, report, tmp_path, client)
        assert result['status'] == 'completed' and result['evaluator_assessment'] == 'acceptable'
        assert len(client.requests) == 6 and result['checks']['retrieval_hops'] == 4
        assert execute(store, report, tmp_path, client) == result and len(client.requests) == 6
        for table, original in before.items():
            assert list(store.db.execute('SELECT * FROM ' + table)) == original
        assert store.db.execute('SELECT count(*) FROM critic_reports').fetchone()[0] == 0
        assert store.db.execute('SELECT count(*) FROM critic_steps').fetchone()[0] == 6
        assert store.db.execute('SELECT count(*) FROM agent_token_usage WHERE usage_status="simulated"').fetchone()[0] == 6
        assert store.db.execute('SELECT supported_finding_rate FROM critic_audit_results').fetchone()[0] == 1
        calls = critic_trace.calls_for(store.db, result['investigation_id'])
        assert [c['role'] for c in calls] == ['critic'] * 5 + ['evaluator']
        # Every compact prompt can be reconstructed exactly from shared evidence/schema.
        source = evidence_for(report)
        for step in critic_trace.compact_trace(store.db, result['investigation_id']):
            schema = ct.Hop.model_json_schema() if step['phase'] == 'hop' else ci.critic.response_schema(report)
            req = step['request_options'] | {'messages': [
                {'role': 'system', 'content': ct.HOP_SYSTEM if step['phase'] == 'hop' else ci.critic.SYSTEM},
                {'role': 'user', 'content': encode(step['request_context'] | {'schema': schema,
                  'evidence': {k: source[k] for k in step['visible_evidence_ids']}})}]}
            assert digest(req) == step['request_sha256']


@pytest.mark.parametrize('decisions,reason,calls', [([], 'critic_ready', 3),
    ([hop('history')], 'no_new_evidence', 3),
    ([hop('training_neighbors', 'proposal_0001')] * 2, 'no_new_evidence', 4)])
def test_early_stopping(tmp_path, decisions, reason, calls):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report, decisions)
        result = execute(store, report, tmp_path, client)
        assert result['stop_reason'] == reason and len(client.requests) == calls


@pytest.mark.parametrize('mutation', ['unseen_citation', 'unknown_molecule', 'future_history', 'arbitrary_tool', 'promote_dominated', 'malformed'])
def test_bad_critic_output_is_recorded_and_audited(tmp_path, mutation):
    def alter(client, title, value, raw):
        if title == 'Hop' and mutation != 'promote_dominated':
            if mutation == 'unseen_citation':
                value['observations'] = [{'category': 'reliability', 'text': 'Claim.', 'evidence_ids': ['context:document:1']}]
            elif mutation == 'unknown_molecule':
                value.update(hop('training_neighbors', 'invented'))
            elif mutation == 'future_history':
                value.update(hop('history')); value['round_id'] = 2
            elif mutation == 'arbitrary_tool':
                value.update(hop()); value['tool'] = 'shell'
            else:
                raw['choices'][0]['message']['content'] = '{'
                return
        elif title == 'Critique' and mutation == 'promote_dominated':
            value['candidates'][-1]['action'] = 'investigate'
        raw['choices'][0]['message']['content'] = encode(value)
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report, alter=alter)
        result = execute(store, report, tmp_path, client)
        assert result['status'] == 'incomplete' and result['checks']['execution_status'] == 'failed'
        assert result['evaluator_assessment'] == 'incomplete'
        assert store.db.execute('SELECT count(*) FROM critic_agent_calls WHERE response IS NOT NULL AND status="failed"').fetchone()[0] == 1


@pytest.mark.parametrize('fault', ['missing_usage', 'bad_usage', 'excess_usage', 'network', 'interrupt'])
def test_uncertain_calls_are_not_retried_and_usage_is_not_zero(tmp_path, fault):
    def alter(client, title, value, raw):
        if title != 'Hop':
            return
        if fault == 'missing_usage': raw.pop('usage')
        if fault == 'bad_usage': raw['usage']['total_tokens'] = 7
        if fault == 'excess_usage': raw['usage'].update(prompt_tokens=999999, total_tokens=1000049)
        if fault == 'network': raise RuntimeError('secret provider error must not be persisted')
        if fault == 'interrupt': raise KeyboardInterrupt()
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report, alter=alter)
        if fault == 'interrupt':
            with pytest.raises(KeyboardInterrupt): execute(store, report, tmp_path, client)
        else:
            execute(store, report, tmp_path, client)
        result = execute(store, report, tmp_path, client)
        assert len(client.requests) == 1 and result['audit_status'] == 'incomplete'
        calls = critic_trace.calls_for(store.db, result['investigation_id'])
        assert critic_trace.charged_tokens(calls) > 0
        assert 'secret provider' not in encode(calls)


def test_received_response_recovery_without_duplicate_network(tmp_path, monkeypatch):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report)
        original = ct.validate_hop
        def interrupted(*args): raise KeyboardInterrupt()
        monkeypatch.setattr(ct, 'validate_hop', interrupted)
        with pytest.raises(KeyboardInterrupt): execute(store, report, tmp_path, client)
        assert store.db.execute('SELECT status FROM critic_agent_calls').fetchone()[0] == 'received'
        monkeypatch.setattr(ct, 'validate_hop', original)
        result = execute(store, report, tmp_path, client)
        assert result['status'] == 'completed' and len(client.requests) == 3


def test_budget_is_enforced_before_requests_and_preview_does_not_write(tmp_path):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report)
        preview = ci.preview(report, tmp_path, config={}, critic_settings={'model':'qwen3-small','max_output_tokens':6000})
        assert preview['maximum_requests'] == 6
        assert store.db.execute('SELECT count(*) FROM critic_investigations').fetchone()[0] == 0
        result = execute(store, report, tmp_path, client, {'max_total_tokens': 20000})
        assert not client.requests and result['audit_status'] == 'incomplete'


def test_oversize_audit_is_incomplete_not_truncated(tmp_path):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        report['critic_context']['evidence']['context:document:huge'] = {'data': 'x' * 20000}
        client = Scripted(report)
        result = execute(store, report, tmp_path, client, {'max_audit_input_bytes': 16000})
        assert len(client.requests) == 2 and result['status'] == 'completed'
        assert result['evaluator_assessment'] == 'incomplete'
        assert store.db.execute('SELECT reason FROM critic_audits').fetchone()[0] == 'input_size_limit'


@pytest.mark.parametrize('fault', ['missing_review','unknown_step','unknown_evidence','unseen_support','false_pass','incomplete_pass','warning_pass'])
def test_audit_contract_cannot_silently_pass(tmp_path, fault):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        packet = audit_packet(report)
        value = {'verdict':'acceptable','summary':'Reviewed.', 'findings':[], 'scientific_checks':scientific_checks(), 'control_reviews':control_reviews(),
                 'finding_reviews':[{'finding_index':0,'support':'supported','explanation':'Supported.','evidence_ids':['policy']}]}
        if fault == 'missing_review': value['finding_reviews'] = []
        elif fault in {'unknown_step','unknown_evidence','warning_pass'}:
            value['findings'] = [{'category':'coverage','severity':'warning' if fault == 'warning_pass' else 'info','text':'Check.',
                                'step_numbers':[99 if fault == 'unknown_step' else 1],
                                'evidence_ids':['absent' if fault == 'unknown_evidence' else 'policy']}]
        elif fault == 'unseen_support':
            packet['trace'][0]['visible_evidence_ids'].remove('policy')
        elif fault == 'false_pass': value['finding_reviews'][0]['support'] = 'uncertain'
        else: packet['trace_complete'] = False
        with pytest.raises(ValueError): critic_auditor.validate_response(encode(value), packet)


def test_numerical_tampering_is_detected_and_not_accepted(tmp_path):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        report['molecules'][1]['metrics']['docking_score'] = -99
        result = execute(store, report, tmp_path, Scripted(report))
        assert 'numeric_snapshot_mismatch' in result['checks']['failures']
        assert result['evaluator_assessment'] == 'incomplete'


def test_config_is_opt_in_and_rejects_unbounded_options():
    assert build_evaluator({'method':'exploratory_pareto','critic':{}}).investigation is None
    for block in ({'max_hops':5}, {'max_hops':True}, {'tools':['shell']}, {'auditor':{'temperature':1}}):
        with pytest.raises(ValueError): ct.settings(block)
    with pytest.raises(ValueError): build_evaluator({'method':'exploratory_pareto','investigation':{}})


def test_outbound_schema_and_validator_keep_seed_out_of_candidate_reviews(tmp_path):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        schema = ci.critic.response_schema(report)
        assert schema['properties']['candidates']['minItems'] == schema['properties']['candidates']['maxItems'] == 3
        assert schema['$defs']['CandidateReview']['properties']['row_id']['enum'] == ['proposal_0001','proposal_0002','proposal_0003']
        value = valid_response(report)
        value['candidates'].append({'row_id':'seed_reference','action':'complete_evidence','rationale':'Baseline.',
                                    'evidence_ids':['molecule:seed_reference']})
        with pytest.raises(ValueError, match='exclude the seed'):
            ci.critic.validate_response(encode(value), report, evidence_for(report))


def test_integrated_evaluator_and_history_include_completed_live_not_replay(tmp_path):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report)
        evaluator = RoundEvaluator(context=context_settings({}), investigation=ct.settings({}),
                                   critic={'model':'qwen3-small','max_output_tokens':6000,'client':client})
        result = evaluator.run(store.db, 1, tmp_path)
        assert result['critic_investigation']['status'] == 'completed'
        assert len(client.requests) == 3
        assert not (tmp_path / 'critic_report.json').exists()
        evaluator.run(store.db, 1, tmp_path)
        assert len(client.requests) == 3
        later = deepcopy(result)
        later['round_id'] = 2
        bundle = collect(store.db, later, tmp_path, context_settings({}))
        assert 'critic_investigations:' in bundle['evidence']['context:history_critic:1']['source']
        store.db.execute("UPDATE critic_investigations SET mode='replay'")
        bundle = collect(store.db, later, tmp_path, context_settings({}))
        assert 'context:history_critic:1' not in bundle['evidence']


def test_audit_interruption_is_not_retried(tmp_path):
    def alter(client, title, value, raw):
        if title == 'Audit': raise KeyboardInterrupt()
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report, alter=alter)
        with pytest.raises(KeyboardInterrupt): execute(store, report, tmp_path, client)
        result = execute(store, report, tmp_path, client)
        assert len(client.requests) == 3 and result['audit_status'] == 'incomplete'
        assert store.db.execute('SELECT reason FROM critic_audits').fetchone()[0] == 'uncertain_request'


def test_final_budget_stop_recovery_reuses_completed_final(tmp_path, monkeypatch):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report)
        # Large maximum future prompts prevent a hop but allow the smaller actual final.
        config = {'max_total_tokens': 160000}
        original = ci._audit
        monkeypatch.setattr(ci, '_audit', lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt): execute(store, report, tmp_path, client, config)
        assert len(client.requests) == 1
        monkeypatch.setattr(ci, '_audit', original)
        result = execute(store, report, tmp_path, client, config)
        assert len(client.requests) == 2 and result['evaluator_assessment'] == 'acceptable'
        assert result['stop_reason'] == 'token_budget'
