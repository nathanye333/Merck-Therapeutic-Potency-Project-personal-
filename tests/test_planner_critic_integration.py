"""Combined controller/Planner/Critic tests with local, scripted model boundaries."""
from dataclasses import replace
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from docking_selection.analysis import write_round_analysis
from strategy_planner.prompts import render_user_prompt
from workflow_controller import Components, RoundConfig, run_round
from workflow_controller.adapters import RDKitChemistry, DiverseSelector
from workflow_controller import planning, planner_feedback as feedback
from workflow_controller.critic_context import settings
from workflow_controller.demo import DemoDocker, DemoPredictor
from workflow_controller.evaluation import RoundEvaluator
from workflow_controller.state import ExperimentStore, encode
from tests.test_critic_investigation import Scripted, report_for, execute
from tests.test_evaluation import populated


class RoundGenerator:
    signature = {"backend": "team_molecular_designer_v1", "model": "offline-fixture", "is_synthetic": True}
    planner_settings = {"enabled": True, "use_llm": False, "max_rounds": 2,
                        "use_previous_critic": True, "plateau_reseed": False}
    def __init__(self):
        self.calls = 0

    def generate(self, context, directory):
        self.calls += 1
        assert context["planner_response"]["round_spec"]["dock_k"] <= 4
        smiles = ["CCO", "CCCO", "CCCCO", "CCCCCO"] if self.calls == 1 else ["CCN", "CCCN", "CCCCN", "CCCCCN"]
        return {"proposals": [{"smiles": s, "parent_id": None, "hypothesis": "Scripted integration fixture"} for s in smiles],
                "usage": {"api_calls": 0}}


class CriticClient(Scripted):
    def create(self, **request):
        payload = json.loads(request["messages"][1]["content"])
        if payload["schema"]["title"] == "Critique":
            self.report = {"molecules": [v for k,v in payload["evidence"].items() if k.startswith("molecule:")]}
        return super().create(**request)


def components():
    client = CriticClient(None)
    chemistry = RDKitChemistry({"min_mw": 40, "max_mw": 500})
    evaluator = RoundEvaluator(critic={"model": "qwen3-small", "max_output_tokens": 6000, "client": client},
                               context=settings({}), investigation={"max_hops": 1})
    return Components(RoundGenerator(), chemistry, DemoPredictor(), DiverseSelector(chemistry, max_similarity=1.0), DemoDocker(), evaluation=evaluator), client


@pytest.mark.parametrize("use_llm", [False, True])
def test_two_rounds_connect_feedback_keep_baseline_budget_and_resume(tmp_path, monkeypatch, use_llm):
    config = RoundConfig("combined", max_proposals=50, docking_budget=5, docking_batch_size=4,
                         seeds=("c1ccccc1N",), dock_seed_baseline=True, docking_budget_scope="round")
    comp, client = components()
    planner_client = Mock()
    comp.generator.client = planner_client
    comp.generator.planner_settings = {**comp.generator.planner_settings, "use_llm": use_llm}
    requests = []
    real_plan = planning.plan_round
    def capture(request, **kwargs):
        requests.append(request)
        soft = json.dumps({
            "stance": "balanced",
            "focus_lineage_ids": [],
            "avoid_lineage_ids": [],
            "knob_deltas": {},
            "rationale_short": "scripted soft knob",
        })
        payload = {"id": "scripted-planner", "model": "offline-fixture", "usage": {"total_tokens": 20},
                   "choices": [{"finish_reason": "stop", "message": {"content": soft}}]}
        planner_client.chat.completions.create.return_value = SimpleNamespace(model_dump=lambda **kw: payload)
        return real_plan(request, **kwargs)
    monkeypatch.setattr(planning, "plan_round", capture)
    summaries=[]
    for rid in (1, 2):
        summaries.append(run_round(replace(config,round_id=rid), comp, tmp_path))
        write_round_analysis(tmp_path/config.run_id,rid)
    assert len(requests)==2 and requests[0].last_critique is None
    assert requests[1].last_critique is not None
    notes=json.loads(requests[1].last_critique.notes)
    assert notes["source_round_id"]==1 and "Potency remains exploratory" in render_user_prompt(requests[1])
    assert all(r["molecule_id"].startswith("mol_") for r in notes["candidates"])
    assert requests[1].last_critique.promote_ids == requests[1].last_critique.demote_ids == []
    assert [s["budget"]["used"] for s in summaries]==[5,4]
    assert all(s["counts"]["docking_succeeded"]==4 for s in summaries)
    assert summaries[1]["seed_baseline"]["round_id"]==1
    assert requests[0].budgets.max_dock_k==4 and requests[1].budgets.max_dock_k==4
    directory=tmp_path/config.run_id/'round_002'
    handoff=json.loads((directory/'planner_feedback.json').read_text())
    assert handoff["status"]=="included" and handoff["audit_verdict"]=="acceptable"
    assert json.loads((directory/'planner_request.json').read_text())["last_critique"]["notes"]==requests[1].last_critique.notes
    before=(directory/'planner_feedback.json').read_bytes()
    count=len(client.requests)
    assert run_round(replace(config,round_id=2),comp,tmp_path)==summaries[1]
    assert len(client.requests)==count and comp.generator.calls==2 and len(requests)==2
    assert planner_client.chat.completions.create.call_count == (2 if use_llm else 0)
    if use_llm:
        sent = planner_client.chat.completions.create.call_args.kwargs
        # Soft-knob LLM: compact stance/knob proposal, not the legacy full plan prompt.
        assert "Lineage rollup" in sent["messages"][1]["content"]
        assert json.loads((directory/'planning/usage.json').read_text())["api_calls"] == 1
    assert (directory/'planner_feedback.json').read_bytes()==before
    with sqlite3.connect(tmp_path/config.run_id/'state.sqlite') as db:
        assert db.execute('SELECT COUNT(*) FROM attempts').fetchone()[0]==9
        assert db.execute("SELECT COUNT(*) FROM critic_investigations WHERE status='completed'").fetchone()[0]==2


@pytest.fixture
def audited(tmp_path):
    with populated(tmp_path) as store:
        report=report_for(store,tmp_path)
        result=execute(store,report,tmp_path,Scripted(report))
        iid=result['investigation_id']
        # This is a test-only simulation of a live-mode stored record, never a live call.
        store.db.execute("UPDATE critic_investigations SET mode='live' WHERE investigation_id=?",(iid,))
        store.db.commit()
        yield store, iid


@pytest.mark.parametrize('fault',['failed','flagged','missing_audit','failed_checks','wrong_round','new_active','replay','invalid_citation'])
def test_feedback_never_uses_ineligible_or_other_round_reports(audited,fault):
    store,iid=audited
    assert feedback.previous_critic(store.db,2)['status']=='included'
    with store.db:
        if fault=='failed':store.db.execute("UPDATE critic_investigations SET status='incomplete'")
        elif fault=='flagged':store.db.execute("UPDATE critic_audits SET verdict='needs_review'")
        elif fault=='missing_audit':store.db.execute('DELETE FROM critic_audits')
        elif fault=='failed_checks':store.db.execute("UPDATE critic_investigations SET checks='{}'")
        elif fault=='wrong_round':store.db.execute('UPDATE critic_investigations SET round_id=99')
        elif fault=='new_active':store.db.execute("UPDATE evaluation_active SET evaluation_id='other'")
        elif fault=='replay':store.db.execute("UPDATE critic_investigations SET mode='replay'")
        else:
            raw=json.loads(store.db.execute('SELECT final_report FROM critic_investigations').fetchone()[0])
            raw['findings'][0]['evidence_ids']=['invented']
            store.db.execute('UPDATE critic_investigations SET final_report=?',(encode(raw),))
    result=feedback.previous_critic(store.db,2)
    assert result['critique'] is None and result['status'] in {'withheld','unavailable'}
    assert feedback.previous_critic(store.db,1)['status']=='first_round'


def test_feedback_is_bounded_and_does_not_truncate_items(audited):
    store,iid=audited
    raw=json.loads(store.db.execute('SELECT final_report FROM critic_investigations').fetchone()[0])
    raw['findings']=[raw['findings'][0] | {'text':'x'*1500} for _ in range(12)]
    store.db.execute('UPDATE critic_investigations SET final_report=?',(encode(raw),));store.db.commit()
    value=feedback.previous_critic(store.db,2)
    assert value['status']=='included' and value['omitted_items']['findings']>0
    assert len(value['critique']['notes'])<=feedback.MAX_NOTES_CHARS
    assert all(len(f['text'])==1500 for f in json.loads(value['critique']['notes'])['findings'])


def test_feedback_keeps_next_steps_when_candidate_list_fills_context(audited):
    store,iid=audited
    row=store.db.execute('SELECT snapshot,final_report FROM critic_investigations WHERE investigation_id=?',(iid,)).fetchone()
    saved,raw=json.loads(row[0]),json.loads(row[1])
    candidate=next(r for r in saved['report']['molecules'] if r['role']=='candidate')
    review=raw['candidates'][0]
    saved['report']['molecules']=[r for r in saved['report']['molecules'] if r['role']!='candidate']
    raw['candidates']=[]
    for i in range(50):
        rid=f'proposal_{i:04d}'
        scorecard=candidate | {'row_id':rid}
        saved['report']['molecules'].append(scorecard)
        saved['evidence']['molecule:'+rid]=scorecard
        raw['candidates'].append(review | {'row_id':rid,'rationale':'Context '*150,'evidence_ids':['molecule:'+rid]})
    store.db.execute('UPDATE critic_investigations SET snapshot=?,final_report=? WHERE investigation_id=?',
                     (encode(saved),encode(raw),iid)); store.db.commit()
    value=feedback.previous_critic(store.db,2)
    assert value['status']=='included' and value['omitted_items']['candidates']>0
    assert json.loads(value['critique']['notes'])['next_steps']==raw['next_steps']
    assert value['omitted_items']['next_steps']==0


def test_run_budget_does_not_reset_or_change_scope(tmp_path):
    config=RoundConfig('budget',max_proposals=50,docking_budget=5,docking_batch_size=4,seeds=('c1ccccc1N',),dock_seed_baseline=True)
    comp,_=components(); comp=replace(comp,evaluation=None)
    assert 'docking_budget_scope' not in config.to_dict()
    assert run_round(config,comp,tmp_path)['budget']['used']==5
    second=run_round(replace(config,round_id=2),comp,tmp_path)
    assert second['status']=='budget_exhausted' and second['budget']['remaining']==0
    assert comp.generator.calls==1
    with pytest.raises(ValueError,match='configuration'):
        run_round(replace(config,round_id=2,docking_budget_scope='round'),comp,tmp_path)


def test_multi_round_driver_runs_the_feedback_loop(tmp_path, monkeypatch):
    from tests.test_run_rounds_script import _load_script
    driver = _load_script()
    config = RoundConfig("driver_combined", max_proposals=50, docking_budget=5, docking_batch_size=4,
                         seeds=("c1ccccc1N",), dock_seed_baseline=True, docking_budget_scope="round")
    comp, _ = components()
    monkeypatch.setattr(driver, "load_config", lambda *args: (config, comp, tmp_path))
    monkeypatch.setattr(driver, "load_analysis", lambda *args: {})
    assert driver.run_multi_round(config_path=tmp_path/'fixture.json', rounds=2, env_file=None,
                                  run_id=config.run_id, start_round=1, verbose=False) == 0
    directory = tmp_path/config.run_id
    assert json.loads((directory/'round_002/planner_feedback.json').read_text())["status"] == "included"
    assert (directory/'multi_round_report.json').is_file()
