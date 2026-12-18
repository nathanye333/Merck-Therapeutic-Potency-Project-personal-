import json
from copy import deepcopy
import pytest
from experiment_memory.edit_trends import outcomes_from_analysis_ranking, compute_edit_trends, compact_edit_trends_block
from scripts.rebuild_edit_trends import rebuild


def rows():
    return [dict(round_id=r, candidate_id=str(i), parent_improvement=d,
                 improved=d>0, slice='local_same_murcko_high_sim', murcko='M',
                 baseline_source=src, explore_hit=False)
            for i,(r,d,src) in enumerate([(1,-1.,'dockstring_dataset'),
             (2,2.,'docked_in_run'),(2,-3.,None),(3,99.,'docked_in_run')])]


def test_extraction_preserves_source_and_parent_score_without_changing_sign():
    result=outcomes_from_analysis_ranking({'ranking':[dict(candidate_id='c', score=-12.,
        parent_improvement=-.3, baseline_source='dockstring_dataset', baseline_score=-12.3)]},round_id=1)
    assert result[0]['baseline_source']=='dockstring_dataset'
    assert result[0]['baseline_score']==-12.3
    assert result[0]['improved'] is False


def test_source_denominators_exclusive_cutoff_and_legacy_unknown():
    original=rows();saved=deepcopy(original)
    t=compute_edit_trends(original,before_round=3)
    assert original==saved
    assert t['n_outcomes']==3
    assert t['slices']['local_same_murcko_high_sim']['win_rate']==pytest.approx(1/3)
    for group in [t,t['slices']['local_same_murcko_high_sim'],t['by_murcko'][0]]:
        s=group['by_baseline_source'];assert sum(x['n'] for x in s.values())==3
        assert s['docked_in_run']['n']==1 and s['docked_in_run']['win_rate']==1
        assert s['dockstring_dataset']['mean_delta']==-1
        assert s['unknown']['n']==1 and s['unknown']['win_rate']==0
    early=compute_edit_trends(original,before_round=2)
    assert early['by_baseline_source']['docked_in_run']['n']==0
    windowed=compute_edit_trends(original,before_round=3,window=1)
    assert windowed['rounds_included']==[2]
    assert windowed['by_baseline_source']['dockstring_dataset']['n']==0


@pytest.mark.parametrize('src',[None,'unknown','external',{},42])
def test_unsupported_source_never_becomes_inrun(src):
    r=rows()[0];r['baseline_source']=src
    t=compute_edit_trends([r],before_round=2)
    assert t['by_baseline_source']['unknown']['n']==1
    assert t['by_baseline_source']['docked_in_run']['win_rate'] is None


def test_legacy_aggregate_prompt_explicitly_qualifies_pooled_statistics():
    t={'window':5,'n_outcomes':7,'slices':{'local':{'n':7,'win_rate':0.,'mean_delta':-.5}}}
    text=compact_edit_trends_block(t)
    assert 'legacy aggregate' in text and 'not same-protocol' in text
    assert 'local: pooled n=7' in text
    assert 'do not infer same-protocol failures' in text


def test_empty_source_counts_do_not_claim_zero_failure_rate():
    t=compute_edit_trends([],before_round=1)
    assert all(s['n']==0 and s['win_rate'] is None for s in t['by_baseline_source'].values())


def source_fixture(tmp_path):
    source=tmp_path/'run';(source/'round_001').mkdir(parents=True)
    row=dict(round_id=1,candidate_id='c',parent_id='p',score=-12.,parent_improvement=-.3,improved=False,slice='local')
    (source/'edit_outcomes.jsonl').write_text(json.dumps(row)+'\n')
    entry={**row,'baseline_source':'dockstring_dataset','baseline_score':-12.3}
    (source/'round_001/docking_analysis.json').write_text(json.dumps({'ranking':[entry]}))
    return source


def test_recover_exact_ranking_join_into_new_directory_only(tmp_path):
    source=source_fixture(tmp_path);before={f:f.read_bytes() for f in source.rglob('*') if f.is_file()}
    destination=tmp_path/'recovered'
    audit=rebuild(source,destination,recover_baseline_provenance=True)
    assert audit['n_known_source_after_recovery']==1
    assert all(f.read_bytes()==b for f,b in before.items())
    row=json.loads((destination/'edit_outcomes.jsonl').read_text())
    assert row['baseline_source']=='dockstring_dataset' and row['baseline_score']==-12.3
    with pytest.raises(ValueError,match='destination'):
        rebuild(source,source/'derived',recover_baseline_provenance=True)


def test_recovery_rejects_contradictory_join_before_writing(tmp_path):
    source=source_fixture(tmp_path);path=source/'round_001/docking_analysis.json'
    a=json.loads(path.read_text());a['ranking'][0]['parent_improvement']=.3;path.write_text(json.dumps(a))
    with pytest.raises(ValueError,match='mismatch'):
        rebuild(source,tmp_path/'out',recover_baseline_provenance=True)
    assert not (tmp_path/'out').exists()


def test_recovery_missing_ranking_is_unknown_not_guessed(tmp_path):
    source=source_fixture(tmp_path);(source/'round_001/docking_analysis.json').unlink()
    rebuild(source,tmp_path/'out',recover_baseline_provenance=True)
    r=json.loads((tmp_path/'out/edit_outcomes.jsonl').read_text())
    assert r['baseline_source']=='unknown' and r['baseline_score'] is None
