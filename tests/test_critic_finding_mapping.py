"""Source findings and audit warnings have separate identities."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from tests.test_critic_isolation import source
from tests.test_critic_recommendations import audit_fixture
from workflow_controller import critic_auditor as auditor, critic_citations as citations
from workflow_controller import critic_recommendations as recommendations
from workflow_controller.state import encode


def six_findings(source):
    packet, value = audit_fixture(source)
    saved = json.loads(Path(__file__).with_name('fixtures').joinpath('critic_finding_mapping_regression.json').read_text())
    packet['final_report']['findings'] = saved['source_findings']
    packet['finding_review_targets'] = auditor.finding_targets(packet['final_report'])
    packet['citation_inventory'] = citations.inventory(packet['final_report'], packet['trace'], packet['evidence'])
    packet['recommendation_inventory'] = recommendations.inventory(packet['final_report'], packet['trace'], packet['evidence'])
    return packet, value, saved


def test_recorded_two_of_six_failure_is_rejected_by_outgoing_schema_and_validator(source):
    packet, value, saved = six_findings(source)
    value['finding_reviews'] = saved['returned_finding_reviews']
    schema = auditor.response_schema(packet['final_report'])
    assert schema["properties"]["finding_reviews"]["minItems"] == 6
    assert schema["properties"]["finding_reviews"]["maxItems"] == 6
    with pytest.raises(ValueError, match='every final finding exactly once'):
        auditor.validate_response(encode(value), packet)
    assert [t['finding_index'] for t in packet['finding_review_targets']] == list(range(6))
    assert [t['source_finding'] for t in packet['finding_review_targets']] == saved['source_findings']


def test_outgoing_schema_accepts_every_identity_once_and_rejects_duplicates(source):
    packet, value, _ = six_findings(source)
    review = value['finding_reviews'][0]
    value['finding_reviews'] = [deepcopy(review) | {'finding_index': i} for i in range(6)]
    field = auditor.response_schema(packet['final_report'])['properties']['finding_reviews']
    assert [r['contains']['properties']['finding_index']['const'] for r in field['allOf']] == list(range(6))
    assert all(r['minContains'] == r['maxContains'] == 1 for r in field['allOf'])
    auditor.validate_response(encode(value), packet)
    value['finding_reviews'].reverse()
    auditor.validate_response(encode(value), packet)
    value['finding_reviews'][0]['finding_index'] = value['finding_reviews'][1]['finding_index']
    with pytest.raises(ValueError, match='every final finding exactly once'):
        auditor.validate_response(encode(value), packet)


def test_source_worklist_cannot_be_replaced_with_audit_warnings(source):
    packet, value = audit_fixture(source)
    packet['finding_review_targets'] = []
    with pytest.raises(ValueError, match='Finding targets differ'):
        auditor.validate_response(encode(value), packet)


def test_historical_v6_audits_do_not_require_new_target_inventory(source):
    packet, value = audit_fixture(source)
    packet['rubric_version'] = 6
    packet.pop('finding_review_targets')
    assert auditor.validate_response(encode(value), packet)['verdict'] == 'acceptable'
