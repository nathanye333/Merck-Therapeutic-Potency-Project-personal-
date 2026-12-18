"""Provider counts and capacity ratios must remain auditable and never guessed."""
import json

import pytest

from tests.test_evaluation import populated
from workflow_controller.critic_usage import ensure_schema
from workflow_controller.evaluation import RoundEvaluator
from workflow_controller.state import encode


def save_report(db, eid, report_id='critic_test', *, usage=None, status='completed', model='Qwen/Qwen3.8-27B',
                base_url='https://ellm.nrp-nautilus.io/v1', response=True):
    identity = {'request':{'model':'qwen3-small','max_tokens':6000},'base_url':base_url}
    raw = {'raw':{'model':model,'usage':usage}} if response else None
    db.execute('INSERT INTO critic_reports VALUES (?,?,?,?,?,?,?)',
               (report_id,eid,status,encode(identity),encode(raw) if raw else None,None,'time'))


def usage_row(db, report_id='critic_test'):
    cursor = db.execute('SELECT * FROM critic_token_usage WHERE report_id=?',(report_id,))
    return dict(zip([d[0] for d in cursor.description],cursor.fetchone()))


def test_backfill_exact_usage_and_ratios_without_changing_saved_reports(tmp_path):
    with populated(tmp_path) as store:
        report = RoundEvaluator().run(store.db,1,tmp_path)
        save_report(store.db,report['evaluation_id'],usage={'prompt_tokens':4476,'completion_tokens':1244,'total_tokens':5720})
        before = store.db.execute('SELECT * FROM critic_reports').fetchall()
        ensure_schema(store.db)
        row = usage_row(store.db)
        assert row['input_tokens'] == 4476 and row['output_tokens'] == 1244 and row['total_tokens'] == 5720
        assert row['context_window_tokens'] == 1000000
        assert row['input_context_ratio'] == pytest.approx(.004476)
        assert row['input_context_pct'] == pytest.approx(.4476)
        assert row['total_context_ratio'] == pytest.approx(.005720)
        assert row['total_context_pct'] == pytest.approx(.5720)
        assert row['usage_status'] == 'provider_reported'
        assert row['limit_basis'] == 'provider_documentation'
        ensure_schema(store.db)
        assert store.db.execute('SELECT * FROM critic_reports').fetchall() == before
        assert store.db.execute('SELECT COUNT(*) FROM critic_token_usage').fetchone()[0] == 1


@pytest.mark.parametrize('usage,expected', [
    (None,(None,None,None,'unavailable')),
    ({'total_tokens':42},(None,None,42,'partial_provider_usage')),
    ({'prompt_tokens':0,'completion_tokens':0,'total_tokens':0},(0,0,0,'provider_reported')),
    ({'prompt_tokens':True,'completion_tokens':-1,'total_tokens':'200'},(None,None,None,'unavailable')),
])
def test_missing_and_invalid_counts_are_not_zero_estimates(tmp_path,usage,expected):
    with populated(tmp_path) as store:
        report = RoundEvaluator().run(store.db,1,tmp_path)
        save_report(store.db,report['evaluation_id'],usage=usage)
        row = usage_row(store.db)
        assert tuple(row[k] for k in ('input_tokens','output_tokens','total_tokens','usage_status')) == expected
        if expected[0] is None:
            assert row['input_context_ratio'] is None and row['input_context_pct'] is None


@pytest.mark.parametrize('model,base_url', [('Qwen/new-version','https://ellm.nrp-nautilus.io/v1'),
                                         ('Qwen/Qwen3.8-27B','https://another-provider.example/v1')])
def test_alias_cannot_assign_wrong_context_limit(tmp_path,model,base_url):
    with populated(tmp_path) as store:
        report = RoundEvaluator().run(store.db,1,tmp_path)
        save_report(store.db,report['evaluation_id'],usage={'prompt_tokens':4476},model=model,base_url=base_url)
        row = usage_row(store.db)
        assert row['input_tokens'] == 4476
        assert row['context_window_tokens'] is None and row['input_context_ratio'] is None


def test_pending_and_failed_responses_included_without_double_counting_cache(tmp_path):
    with populated(tmp_path) as store:
        report = RoundEvaluator().run(store.db,1,tmp_path)
        save_report(store.db,report['evaluation_id'],status='reserved',response=False)
        pending = usage_row(store.db)
        assert pending['input_tokens'] is None and pending['context_window_tokens'] is None
        raw = {'raw':{'model':'Qwen/Qwen3.8-27B', 'usage':{'prompt_tokens':12,'completion_tokens':4,'total_tokens':16}}}
        store.db.execute("UPDATE critic_reports SET status='failed',response=?",(encode(raw),))
        failed = usage_row(store.db)
        assert failed['input_tokens'] == 12 and failed['status'] == 'failed'
        assert store.db.execute('SELECT COUNT(*) FROM critic_token_usage').fetchone()[0] == 1


def test_usage_cli_never_initializes_model_client(tmp_path,monkeypatch,capsys):
    import sys
    import openai
    from workflow_controller.critic_usage import main
    with populated(tmp_path) as store:
        report = RoundEvaluator().run(store.db,1,tmp_path)
        save_report(store.db,report['evaluation_id'],usage={'prompt_tokens':4476,'completion_tokens':1244,'total_tokens':5720})
        store.db.commit()
    def forbidden(*args,**kwargs):
        raise AssertionError('Usage backfill must never initialize an API client')
    monkeypatch.setattr(openai,'OpenAI',forbidden)
    monkeypatch.setattr(sys,'argv',['critic_usage','--database',str(tmp_path/'state.sqlite')])
    main()
    assert json.loads(capsys.readouterr().out)[0]['input_context_pct'] == .4476
