import json

import pytest

from tests.test_evaluation import populated
from tests.test_critic_investigation import Scripted, execute, report_for
from workflow_controller import critic_audit_resume as resume, critic_trace as ledger


@pytest.fixture
def blocked(tmp_path):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        report['critic_context']['evidence']['context:document:huge'] = {'data': 'x' * 20000}
        client = Scripted(report)
        result = execute(store, report, tmp_path, client, {'max_audit_input_bytes': 16000})
        iid = result['investigation_id']
        saved = json.loads(store.db.execute('SELECT config FROM critic_investigations WHERE investigation_id=?', (iid,)).fetchone()[0])
        config = saved | {'max_audit_input_bytes': 400000, 'max_total_tokens': 800000,
                          'auditor': saved['auditor'] | {'max_output_tokens': 12000}}
        assert len(client.requests) == 2 and result['audit_status'] == 'incomplete'
        yield store, report, iid, config, client


def test_resume_only_audit_preserves_original_and_caches(blocked, tmp_path):
    store, report, iid, config, client = blocked
    tables = ('attempts', 'molecules', 'stages', 'rounds', 'critic_investigations', 'critic_retrievals')
    before = {t: list(store.db.execute('SELECT * FROM ' + t)) for t in tables}
    original = ledger.rows(store.db, 'SELECT * FROM critic_audits')[0]
    plan = resume.prepare(store.db, iid, config)
    assert plan['maximum_new_requests'] == 1
    assert list(store.db.execute('SELECT * FROM critic_investigations')) == before['critic_investigations']
    result = resume.run(store.db, iid, tmp_path, config, client=client)
    assert result['audit_status'] == 'completed' and result['evaluator_assessment'] == 'acceptable'
    assert len(client.requests) == 3
    assert json.loads(store.db.execute('SELECT plan FROM critic_audit_resumptions').fetchone()[0])['original_audit'] == original
    for table, rows in before.items():
        assert list(store.db.execute('SELECT * FROM ' + table)) == rows
    assert resume.run(store.db, iid, tmp_path, config, client=client) == result
    assert len(client.requests) == 3


@pytest.mark.parametrize('fault', ['network', 'interrupt', 'invalid'])
def test_uncertain_or_invalid_audit_never_retries(blocked, tmp_path, fault):
    store, report, iid, config, _ = blocked
    def alter(client, title, value, raw):
        if fault == 'network':
            raise RuntimeError('provider failure')
        if fault == 'interrupt':
            raise KeyboardInterrupt()
        raw['choices'][0]['message']['content'] = '{'
    client = Scripted(report, alter=alter)
    if fault == 'interrupt':
        with pytest.raises(KeyboardInterrupt):
            resume.run(store.db, iid, tmp_path, config, client=client)
    else:
        result = resume.run(store.db, iid, tmp_path, config, client=client)
        assert result['audit_status'] == 'incomplete'
    result = resume.run(store.db, iid, tmp_path, config, client=client)
    assert result['audit_status'] == 'incomplete' and len(client.requests) == 1


@pytest.mark.parametrize('change', [
    {'max_hops': 1}, {'max_audit_input_bytes': 16000},
    {'auditor': {'model': 'other', 'max_output_tokens': 6000}},
])
def test_invalid_or_insufficient_override_does_not_mutate(blocked, change):
    store, _, iid, config, _ = blocked
    before = list(store.db.execute('SELECT * FROM critic_audits'))
    with pytest.raises(ValueError):
        resume.prepare(store.db, iid, config | change)
    assert list(store.db.execute('SELECT * FROM critic_audits')) == before


def test_existing_dispatched_audit_cannot_be_replaced(blocked):
    store, _, iid, config, _ = blocked
    store.db.execute("UPDATE critic_agent_calls SET role='evaluator' WHERE step_number=1")
    store.db.commit()
    with pytest.raises(ValueError, match='already dispatched'):
        resume.prepare(store.db, iid, config)


def test_resume_identity_rejects_configuration_change(blocked, tmp_path):
    store, _, iid, config, client = blocked
    resume.run(store.db, iid, tmp_path, config, client=client)
    with pytest.raises(ValueError, match='identity changed'):
        resume.run(store.db, iid, tmp_path, config | {'max_total_tokens': 900000}, client=client)
    assert len(client.requests) == 3
