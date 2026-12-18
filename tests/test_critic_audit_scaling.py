from copy import deepcopy
import json
from unittest.mock import patch

import pytest

from tests.test_critic_isolation import source
from tests.test_critic_investigation import Scripted
from tests.test_critic_recommendations import audit_fixture
from workflow_controller import critic_audit_wire as wire, critic_auditor as auditor, critic_citations as citations
from workflow_controller import critic_recommendations as recommendations, critic_reaudit as retry, critic_trace as ledger
from workflow_controller import critic_investigation as ci, critic_tools as ct
from workflow_controller.planner_feedback import previous_critic
from workflow_controller.state import encode


def test_lossless_references_preserve_untrusted_reference_literals_and_escaped_keys():
    value = {'a/b~c': ['same evidence ' * 100], '$audit_ref': '/do-not-follow'}
    original = {'schema': {'title': 'Audit'}, 'first': value, 'other': deepcopy(value), 'literal': {'$audit_ref': '/invented'}}
    packed = wire.pack(original)
    assert wire.unpack(packed) == original
    assert packed['literal'] == original['literal']
    assert len(encode(packed)) < len(encode(original))
    bad = deepcopy(packed)
    bad['shared_references']['/other'] = '/other'
    bad['other'] = {'$audit_ref': '/other'}
    with pytest.raises(ValueError, match='Cyclic'):
        wire.unpack(bad)


def test_audit_can_review_fifty_candidates_without_omitting_any(source):
    packet, _ = audit_fixture(source)
    candidate = packet['final_report']['candidates'][0]
    packet['final_report']['candidates'] = [deepcopy(candidate) | {'row_id': f'proposal_{i:04d}'} for i in range(50)]
    packet['citation_inventory'] = citations.inventory(packet['final_report'],packet['trace'],packet['evidence'])
    packet['recommendation_inventory'] = recommendations.inventory(packet['final_report'],packet['trace'],packet['evidence'])
    payload = {'schema': auditor.response_schema(packet['final_report']), **packet}
    req = ci.request(auditor.SYSTEM,wire.pack(payload),'fixture',16000,compact=True)
    assert wire.unpack(json.loads(req['messages'][1]['content'])) == payload
    auditor.validate_live_request(req,packet)
    raw = Scripted(source[1]).create(**req).model_dump()
    value = json.loads(raw['choices'][0]['message']['content'])
    result = auditor.validate_response(encode(value),packet)
    assert len(result['recommendation_reviews']) == len(packet['recommendation_inventory']['recommendation_refs']) > 50
    value['recommendation_reviews'].pop()
    with pytest.raises(ValueError,match='every recommendation'):
        auditor.validate_response(encode(value),packet)
    tampered = deepcopy(req)
    wire_packet=json.loads(tampered['messages'][1]['content'])
    wire_packet['final_report']['candidates'][0]['rationale']='Unsupported replacement'
    tampered['messages'][1]['content']=wire.encode_payload(wire_packet)
    with pytest.raises(ValueError,match='boundary violation'):
        auditor.validate_live_request(tampered,packet)


def test_coverage_without_a_mechanical_claim_is_impossible_in_v6_schema():
    from tests.test_critic_recommendations import warning_for
    value=warning_for('findings[0]') | {'category':'coverage','severity':'info','citation_claims':[]}
    with pytest.raises(ValueError):
        auditor.CoverageFindingV6.model_validate(value)
    with pytest.raises(ValueError):
        auditor.OtherFindingV6.model_validate(value)
    assert auditor.response_schema()['$defs']['CoverageFindingV6']['properties']['citation_claims']['minItems']==1
    value['category']='evidence_relevance'
    assert auditor.OtherFindingV6.model_validate(value).citation_claims==[]


def timed_out(source):
    db,report,iid,directory=source[0].db,source[1],source[2],source[3]
    with db:
        db.execute("UPDATE critic_investigations SET mode='live' WHERE investigation_id=?",(iid,))
        db.execute("UPDATE critic_audits SET status='incomplete',verdict='incomplete',reason='request_error',payload=NULL WHERE investigation_id=?",(iid,))
        db.execute("UPDATE critic_agent_calls SET status='failed',usage_status='unknown',input_tokens=NULL,output_tokens=NULL,total_tokens=NULL WHERE role='evaluator'")
    cfg=ct.settings({'max_audit_input_bytes':400000,'max_total_tokens':800000,'audit_timeout_seconds':600})
    return db,report,iid,directory,cfg


def test_new_attempt_preserves_timeout_and_routes_valid_feedback(source):
    db,report,iid,directory,cfg=timed_out(source)
    tables=['critic_audits','critic_agent_calls','critic_investigations','attempts','molecules','stages','rounds']
    before={t:db.execute('SELECT * FROM '+t+' ORDER BY rowid').fetchall() for t in tables}
    with pytest.raises(ValueError,match='Explicit authorization'):
        retry.prepare(db,iid,'approved-new-attempt',cfg)
    aid,plan=retry.prepare(db,iid,'approved-new-attempt',cfg,allow_uncertain=True)
    assert plan['charged_prior_tokens']==ledger.charged_tokens(ledger.calls_for(db,iid))
    client=Scripted(report)
    result=retry.run(db,iid,directory,'approved-new-attempt',cfg,allow_uncertain=True,client=client)
    assert result['verdict']=='acceptable' and len(client.requests)==1
    feedback=previous_critic(db,2)
    assert feedback['status']=='included' and feedback['audit_id']==aid
    assert retry.run(db,iid,directory,'approved-new-attempt',cfg,client=client)==result
    assert len(client.requests)==1
    for t in tables:
        assert db.execute('SELECT * FROM '+t+' ORDER BY rowid').fetchall()==before[t]
    with db:
        db.execute("UPDATE critic_investigations SET checks='{}' WHERE investigation_id=?",(iid,))
    assert previous_critic(db,2)['status']=='withheld'


@pytest.mark.parametrize('fault',['timeout','interrupt','unknown_usage','invalid'])
def test_new_attempt_never_automatically_retries_a_failed_or_uncertain_call(source,fault):
    db,report,iid,directory,cfg=timed_out(source)
    def alter(client,title,value,raw):
        if fault=='timeout': raise TimeoutError()
        if fault=='interrupt': raise KeyboardInterrupt()
        if fault=='unknown_usage': raw.pop('usage')
        if fault=='invalid': raw['choices'][0]['message']['content']='{'
    client=Scripted(report,alter=alter)
    if fault=='interrupt':
        with pytest.raises(KeyboardInterrupt):
            retry.run(db,iid,directory,'new-attempt',cfg,allow_uncertain=True,client=client)
    else:
        retry.run(db,iid,directory,'new-attempt',cfg,allow_uncertain=True,client=client)
    assert retry.run(db,iid,directory,'new-attempt',cfg,client=client)['status']=='incomplete'
    assert len(client.requests)==1 and previous_critic(db,2)['status']=='withheld'


def test_timeout_is_applied_to_actual_sdk_construction_without_retries(source):
    db,report,iid,directory,cfg=timed_out(source)
    with patch('workflow_controller.critic_investigation.read_api_key',return_value='offline-fixture-key'), \
         patch('openai.OpenAI',return_value=Scripted(report)) as constructor:
        result=retry.run(db,iid,directory,'timeout-test',cfg,allow_uncertain=True)
    assert result['status']=='completed'
    assert constructor.call_args.kwargs['timeout']==600
    assert constructor.call_args.kwargs['max_retries']==0
