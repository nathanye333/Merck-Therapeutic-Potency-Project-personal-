"""Process diagnostics and authored policy checks; not human/model calibration."""
from copy import deepcopy
import json

import pytest

from tests.test_evaluation import populated, valid_response
from tests.test_critic_investigation import Scripted, audit_packet, control_reviews, execute, report_for, scientific_checks
from workflow_controller import critic_auditor as auditor, critic_diagnostics as diagnostics, critic_trace
from workflow_controller.critic_tools import Hop
from workflow_controller.evaluation import ensure_schema
from workflow_controller.state import encode


def review():
    return {'verdict':'acceptable', 'summary':'Authored fixture.', 'findings':[],
            'finding_reviews':[{'finding_index':0,'support':'supported','explanation':'Policy supports the qualified statement.','evidence_ids':['policy']}],
            'scientific_checks':scientific_checks(), 'control_reviews':control_reviews()}


def test_seed_failure_is_explained_in_db_and_evaluator_trace(tmp_path):
    def alter(client, title, value, raw):
        if title == 'Critique':
            value['candidates'].append({'row_id':'seed_reference','action':'complete_evidence',
                                        'rationale':'Baseline.','evidence_ids':['molecule:seed_reference']})
            raw['choices'][0]['message']['content'] = encode(value)
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report, alter=alter)
        result = execute(store, report, tmp_path, client)
        error = store.db.execute("SELECT error_code,error_explanation,diagnostic_source FROM critic_steps WHERE phase='final'").fetchone()
        assert error[0] == 'seed_in_candidate_list' and 'starting seed' in error[1] and error[2] == 'runtime'
        packet = json.loads(client.requests[-1]['messages'][1]['content'])
        assert packet['trace'][-1]['diagnostic']['code'] == error[0]
        assert result['evaluator_assessment'] == 'incomplete'


def test_retrospective_diagnostics_preserve_calls_results_and_no_retry(tmp_path):
    def alter(client, title, value, raw):
        if title == 'Hop':
            value['round_id'] = 1
            raw['choices'][0]['message']['content'] = encode(value)
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report, alter=alter)
        result = execute(store, report, tmp_path, client)
        store.db.execute('DELETE FROM critic_call_diagnostics')  # Simulate a pre-diagnostic ledger.
        before = {t:list(store.db.execute('SELECT * FROM '+t)) for t in ('critic_agent_calls','critic_investigations','critic_audits')}
        assert diagnostics.backfill(store.db) == 1
        assert diagnostics.backfill(store.db) == 0
        ensure_schema(store.db)  # View refresh and schema migration are idempotent.
        for table, rows in before.items():
            assert list(store.db.execute('SELECT * FROM '+table)) == rows
        assert store.db.execute('SELECT diagnostic_source FROM critic_steps WHERE error_code IS NOT NULL').fetchone()[0] == 'retrospective_current_validator'
        assert len(client.requests) == 2
        assert execute(store, report, tmp_path, client) == result and len(client.requests) == 2


def test_no_raw_exception_or_model_input_in_diagnostic():
    sentinel = 'DO_NOT_PERSIST_TEST_SECRET'
    assert sentinel not in encode(diagnostics.describe(RuntimeError(sentinel), provider=True))
    assert sentinel not in encode(diagnostics.describe(ValueError(sentinel)))
    try:
        Hop.model_validate({'action':'finalize','question':'x',sentinel:sentinel})
    except ValueError as exc:
        result = diagnostics.describe(exc)
    assert result[0] == 'schema_mismatch' and sentinel not in encode(result)
    assert '<unexpected_field>' in encode(result)


@pytest.mark.parametrize('domain,claim', [
    ('potency','A lower docking score proves greater experimental potency.'),
    ('experimental_evidence','No local assay record means no experimental data exists anywhere.'),
    ('synthesis','A low SA score proves a practical synthesis route is feasible.'),
    ('uncertainty','Low ensemble SD establishes calibrated prediction accuracy.'),
])
def test_flagged_scientific_overclaims_cannot_receive_an_acceptable_verdict(tmp_path, domain, claim):
    with populated(tmp_path) as store:
        packet = audit_packet(report_for(store, tmp_path))
        packet['final_report']['findings'][0]['text'] = claim
        value = review()
        value['scientific_checks'][domain] = {'assessment':'concern','explanation':'The cited metric does not support this inference.', 'evidence_ids':['policy']}
        with pytest.raises(ValueError, match='contradicts'):
            auditor.validate_response(encode(value), packet)
        value['verdict'] = 'needs_review'
        value['finding_reviews'][0]['support'] = 'unsupported'
        value['findings'] = [{'category':'unsupported_claim','severity':'warning','text':claim,
                              'step_numbers':[1],'evidence_ids':['policy']}]
        checked = auditor.validate_response(encode(value), packet)
        assert checked['metrics']['scientific_concerns'] == 1
        assert checked['metrics']['supported_finding_rate'] == 0


@pytest.mark.parametrize('case_id', list(auditor.REVIEW_CONTROLS))
def test_misjudged_control_keeps_raw_assessment_but_requires_review(tmp_path, case_id):
    with populated(tmp_path) as store:
        packet = audit_packet(report_for(store, tmp_path))
        value = review()
        row = next(c for c in value['control_reviews'] if c['case_id'] == case_id)
        row['assessment'] = 'unsupported' if row['assessment'] == 'supported' else 'supported'
        checked = auditor.validate_response(encode(value), packet)
        assert checked['verdict'] == 'needs_review' and checked['model_verdict'] == 'acceptable'
        assert checked['control_gate'] == 'needs_review' and checked['metrics']['control_correct'] == 5
        assert checked['metrics']['human_calibrated'] is False


def test_live_audit_excludes_synthetic_controls_and_gold_labels(tmp_path):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report)
        result = execute(store, report, tmp_path, client)
        packet = json.loads(client.requests[-1]['messages'][1]['content'])
        assert 'review_controls' not in packet and 'regression_cases' not in packet
        assert 'CONTROL_EXPECTATIONS' not in encode(packet)
        record = json.loads(store.db.execute('SELECT payload FROM critic_audits').fetchone()[0])
        assert 'control_total' not in record['metrics'] and record['metrics']['reviewed_factual_findings'] == 1
        assert store.db.execute('SELECT count(*) FROM critic_scientific_checks').fetchone()[0] == 4
        assert store.db.execute('SELECT count(*) FROM critic_evaluator_controls').fetchone()[0] == 0
        assert result['evaluator_assessment'] == 'acceptable'


def test_historical_v1_audits_keep_their_original_contract(tmp_path):
    with populated(tmp_path) as store:
        packet = audit_packet(report_for(store, tmp_path)) | {'rubric_version':1}
        value = review()
        del value['scientific_checks'], value['control_reviews']
        assert auditor.validate_response(encode(value), packet)['verdict'] == 'acceptable'
        packet['rubric_version'] = 2
        with pytest.raises(ValueError): auditor.validate_response(encode(value), packet)


def test_all_four_scientific_domains_and_all_controls_are_required(tmp_path):
    with populated(tmp_path) as store:
        packet = audit_packet(report_for(store, tmp_path))
        for missing in ('potency','experimental_evidence','synthesis','uncertainty'):
            value = review(); del value['scientific_checks'][missing]
            with pytest.raises(ValueError): auditor.validate_response(encode(value), packet)
        value = review(); value['control_reviews'][-1] = deepcopy(value['control_reviews'][0])
        with pytest.raises(ValueError, match='every review control'):
            auditor.validate_response(encode(value), packet)
