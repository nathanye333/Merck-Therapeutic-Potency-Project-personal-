"""Scientific decision boundaries and review recovery, without external calls."""
from copy import deepcopy
from contextlib import closing
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from workflow_controller import Components, RoundConfig, run_round
from workflow_controller.critic import evidence_for, prepare_request, review, validate_response
from workflow_controller.evaluation import RoundEvaluator, build_evaluator, dominates, evaluate, snapshot
from workflow_controller.molecule_metrics import update_metrics
from workflow_controller.state import ExperimentStore, digest, encode


def populated(tmp_path):
    store = ExperimentStore(tmp_path / 'state.sqlite')
    store.initialize(RoundConfig('review', max_proposals=4, docking_budget=5), {})
    seed = {'candidate_id': 'seed', 'canonical_smiles': 'CCO', 'eligible': True, 'role': 'seed'}
    rows = [{'candidate_id': f'c{i}', 'proposal_id': f'proposal_{i:04d}', 'canonical_smiles': smi,
             'eligible': True, 'reasons': [], 'status': 'eligible'}
            for i, smi in enumerate(['CCN','CCC','CCCC'],1)]
    store.add_molecule(0,seed)
    for row in rows:
        store.add_molecule(1,row)
    store.set_stage(1,'screening','completed',rows)
    store.set_stage(1,'seed_baseline','completed',seed)
    update_metrics(store.db)
    with store.db:
        for row, score, qed, sa in zip([seed,*rows], [-7.7,-7.8,-7.9,-7.4], [.775,.69,.69,.67], [1.7,2.5,2.54,2.6]):
            payload = {'canonical_smiles':row['canonical_smiles'],
                       'measurement':{'score':score,'endpoint':'F2_docking_score','units':'kcal/mol','direction':'minimize'}}
            store.db.execute('INSERT INTO attempts VALUES (?,?,?,?,?)', (row['candidate_id'],1,row['candidate_id'],'completed',encode(payload)))
            store.db.execute('UPDATE molecule_metrics SET qed=?,sa_score=? WHERE molecule_id=?',(qed,sa,row['candidate_id']))
        model={'model_id':'test_model','endpoint':'human_thrombin_pic50','units':'-log10(M)',
               'direction':'maximize','deployment_status':'research_only'}
        store.db.execute('INSERT INTO potency_models VALUES (?,?)',('test_model',encode(model)))
        store.db.execute('INSERT INTO potency_active_model VALUES (1,?)',('test_model',))
        for row, value in zip([seed,*rows],[6,5,4,99]):
            store.db.execute('INSERT INTO molecule_potency_predictions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',(
                row['candidate_id'],'test_model',digest(row['canonical_smiles']),row['canonical_smiles'],row['canonical_smiles'],
                value,.1,.2,'low_similarity','completed',None,'time'))
    store.set_round(1,'completed',{'status':'completed'})
    return closing(store)


def test_directions_ties_and_exact_tradeoffs():
    x={'docking_score':-8,'qed':.7,'sa_score':2,'predicted_pic50':3}
    assert not dominates(x,x)
    for better in [x|{'docking_score':-8.1},x|{'qed':.71},x|{'sa_score':1.9}]:
        assert dominates(better,x) and not dominates(x,better)
    assert not dominates(x|{'docking_score':-9,'sa_score':3},x)
    assert not dominates(x|{'predicted_pic50':99},x)


def test_parent_counts_potency_support_only_and_missing_values(tmp_path):
    with populated(tmp_path) as store:
        data=snapshot(store.db,1)
        result=evaluate(data)
        seed,c1,c2,c3=result['molecules']
        assert result['counts']=={'candidates':3,'complete':3,'candidate_shortlist':2,'references':1}
        assert seed['docking_vs_seed'] is None and seed['pic50_vs_seed'] is None
        assert c1['docking_vs_seed']==.1 and c1['pic50_vs_seed']==-1
        assert c3['pareto_status']=='dominated' and 'seed' in c3['dominated_by']
        assert all(r['potency_use']=='supporting_only' for r in result['molecules'])
        data['molecules'][1]['descriptors']['qed']=None
        data['molecules'][2]['eligible']=False
        rows=evaluate(data)['molecules']
        assert rows[1]['evaluation_status']=='incomplete' and rows[1]['pareto_status']=='unavailable'
        assert rows[1]['metrics']['qed'] is None
        assert rows[2]['evaluation_status']=='excluded' and rows[2]['docking_vs_seed'] is None


@pytest.mark.parametrize('change',[{'units':'pIC50'},{'endpoint':'other'},{'direction':'maximize'},{'score':float('nan')}])
def test_incompatible_docking_never_enters_front(tmp_path,change):
    with populated(tmp_path) as store:
        data=snapshot(store.db,1)
        data['molecules'][1]['docking']['payload']['measurement'].update(change)
        row=evaluate(data)['molecules'][1]
        assert row['evaluation_status']=='incomplete' and row['metrics']['docking_score'] is None


def test_versioned_snapshot_ignores_future_attempts_and_preserves_tables(tmp_path):
    with populated(tmp_path) as store:
        tables=['run','rounds','stages','molecules','attempts','events','molecule_metrics','molecule_potency_predictions']
        before={t:list(map(tuple,store.db.execute(f'SELECT * FROM {t}'))) for t in tables}
        evaluator=RoundEvaluator()
        first=evaluator.run(store.db,1,tmp_path)
        assert evaluator.run(store.db,1,tmp_path)==first
        assert {t:list(map(tuple,store.db.execute(f'SELECT * FROM {t}'))) for t in tables}==before
        with store.db:
            store.db.execute('INSERT INTO attempts VALUES (?,?,?,?,?)',('future',2,'c1','completed',encode({
                'canonical_smiles':'CCN','measurement':{'score':-99,'endpoint':'F2_docking_score','units':'kcal/mol','direction':'minimize'}})))
        assert evaluator.run(store.db,1,tmp_path)==first
        with store.db:
            store.db.execute("UPDATE molecule_potency_predictions SET predicted_pic50=7 WHERE molecule_id='c1'")
        newer=evaluator.run(store.db,1,tmp_path)
        assert newer['evaluation_id']!=first['evaluation_id']
        assert store.db.execute('SELECT COUNT(*) FROM round_evaluations').fetchone()[0]==2
        saved=json.loads(store.db.execute('SELECT payload FROM round_evaluations WHERE evaluation_id=?',(first['evaluation_id'],)).fetchone()[0])
        assert saved['molecules'][1]['metrics']['predicted_pic50']==5
        assert store.db.execute('SELECT COUNT(*) FROM molecule_evaluation_results').fetchone()[0]==4
        sql=Path('examples/readable-views.sql').read_text()
        store.db.executescript(sql)
        # This candidate has a later docking attempt with no evaluation: no stale review is attached.
        assert store.db.execute("SELECT pareto_status FROM molecule_results WHERE molecule_id='c1'").fetchone()[0] is None


def valid_response(report):
    return {'outcome':'exploratory_only',
            'findings':[{'category':'reliability','text':'Potency remains exploratory.','evidence_ids':['validation','policy']}],
            'candidates':[{'row_id':r['row_id'],'action':'investigate' if r['pareto_status']=='on_front' else 'deprioritize',
                           'rationale':'Review the saved trade-offs.','evidence_ids':['molecule:'+r['row_id']]}
                          for r in report['molecules'] if r['role']=='candidate'],
            'next_steps':[{'action':'inspect_docking_poses','rationale':'Inspect the proposed poses.','evidence_ids':['round']}]}


class Client:
    def __init__(self,payload=None,error=None):
        self.payload,self.error,self.calls=payload,error,0
        self.chat=SimpleNamespace(completions=self)

    def create(self,**kwargs):
        self.calls+=1
        if self.error:
            raise self.error
        value={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(self.payload)}}],
               'usage':{'total_tokens':100}}
        return SimpleNamespace(model_dump=lambda **kw:value)


def test_critic_caches_responses_and_rejects_unsupported_recommendations(tmp_path):
    with populated(tmp_path) as store:
        report=RoundEvaluator().run(store.db,1,tmp_path)
        payload=valid_response(report)
        client=Client(payload)
        first=review(store.db,report,tmp_path,client=client)
        assert first['status']=='completed'
        assert review(store.db,report,tmp_path,client=client)==first and client.calls==1
        bad=deepcopy(payload);bad['findings'][0]['evidence_ids']=['invented']
        with pytest.raises(ValueError): validate_response(json.dumps(bad),report,evidence_for(report))
        bad=deepcopy(payload);bad['candidates'][-1]['action']='investigate'
        with pytest.raises(ValueError): validate_response(json.dumps(bad),report,evidence_for(report))
        bad=deepcopy(payload);bad['candidates'][0]['row_id']='seed_reference'
        with pytest.raises(ValueError): validate_response(json.dumps(bad),report,evidence_for(report))


@pytest.mark.parametrize('error',[RuntimeError('do not persist this provider string'),KeyboardInterrupt()])
def test_critic_failure_or_uncertain_outcome_is_not_retried(tmp_path,error):
    with populated(tmp_path) as store:
        report=RoundEvaluator().run(store.db,1,tmp_path)
        client=Client(error=error)
        if isinstance(error,KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt): review(store.db,report,tmp_path,client=client)
        else:
            assert review(store.db,report,tmp_path,client=client)['status']=='failed'
        result=review(store.db,report,tmp_path,client=client)
        assert result['status'] in {'failed','reserved'} and client.calls==1
        assert 'do not persist' not in (tmp_path/'critic_report.json').read_text()
        assert store.db.execute('SELECT status FROM rounds').fetchone()[0]=='completed'


def test_controller_review_on_new_round_and_resume_without_scientific_repeats(tmp_path):
    from workflow_controller.demo import DemoDocker, DemoPredictor
    from workflow_controller.adapters import FixedGenerator, RDKitChemistry, DiverseSelector
    chemistry=RDKitChemistry({'min_mw':0,'max_mw':500})
    components=Components(FixedGenerator([{'smiles':'CCN','hypothesis':'test','parent_id':None}]),
                          chemistry,DemoPredictor(),DiverseSelector(chemistry),DemoDocker(),evaluation=RoundEvaluator())
    config=RoundConfig('integration',max_proposals=1,docking_budget=1)
    run_round(config,components,tmp_path)
    def forbidden(*args,**kwargs): raise AssertionError('No repeated scientific work')
    components.generator.generate=forbidden
    components.predictor.predict=forbidden
    components.docker.dock=forbidden
    run_round(config,components,tmp_path)
    path=tmp_path/'integration/state.sqlite'
    import sqlite3
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT COUNT(*) FROM round_evaluations').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM attempts').fetchone()[0]==1
        # Synthetic docking cannot masquerade as a real F2 Pareto result.
        assert db.execute('SELECT pareto_status FROM molecule_evaluations').fetchone()[0]=='unavailable'


def test_rejects_unknown_policy_and_critic_settings():
    for block in ({'method':'weighted'}, {'method':'exploratory_pareto','weights':[1]},
                  {'method':'exploratory_pareto','critic':{'max_output_tokens':True}},
                  {'method':'exploratory_pareto','critic':{'max_attempts':10}}):
        with pytest.raises(ValueError): build_evaluator(block)


def test_preview_writes_exact_request_without_network_or_reservation(tmp_path,monkeypatch):
    import sys
    import openai
    from workflow_controller.evaluation import main
    config=tmp_path/'config.json'
    config.write_text(json.dumps({'evaluation':{'method':'exploratory_pareto','critic':{'model':'qwen3-small'}}}))
    with populated(tmp_path):
        pass
    def forbidden(*args,**kwargs): raise AssertionError('Preview must not initialize an API client')
    monkeypatch.setattr(openai,'OpenAI',forbidden)
    monkeypatch.setattr(sys,'argv',['evaluation','--database',str(tmp_path/'state.sqlite'),
                                   '--config',str(config),'--critic-preview'])
    main()
    output=tmp_path/'round_001'
    preview=json.loads((output/'critic_request_preview.json').read_text())
    report=json.loads((output/'critic_evaluation_preview.json').read_text())
    report_id,request=prepare_request(report)
    assert preview=={'report_id':report_id,**request}
    assert 'api_key' not in json.dumps(preview)
    import sqlite3
    with sqlite3.connect(tmp_path/'state.sqlite') as db:
        assert db.execute('SELECT COUNT(*) FROM critic_reports').fetchone()[0]==0
        assert db.execute('SELECT COUNT(*) FROM round_evaluations').fetchone()[0]==0
