import json
from pathlib import Path
import pytest
from experiment_memory.structure_context import canonical_smiles, structure_observations_from_hint, render_structure_observations
from experiment_memory.verified_edits import describe_edit
from experiment_memory.lineage_summary import compact_lineage_block
from strategy_planner.schemas import PlannerRequest
from strategy_planner.rules import rules_planner
from strategy_planner.soft_llm import build_soft_llm_messages

FIXTURES=Path(__file__).parent/'fixtures/week9_structure_comparison'

def request(rid=3):return PlannerRequest.model_validate(json.loads((FIXTURES/f'R{rid}_request.json').read_text()))

def test_real_r3_edit_labels_and_recomputed_details():
    req=request();hint=req.optional_trajectory_hint
    rows=json.loads(structure_observations_from_hint(hint.structure_observations,hint.note,before_round=3))
    assert [r['structural_change'] for r in rows]==[
        'terminal_F_relocation','terminal_F_removal','terminal_F_addition',
        'linker_CH2_removal_site_ambiguous','unknown_parent_unavailable','terminal_amino_to_methyl']
    assert rows[0]['edit_details']['parent_sites'] and rows[0]['edit_details']['candidate_sites']
    assert 'C(F)(F)F' in rows[1]['edit_details']['parent_environment']
    assert rows[3]['edit_details']['parent_sites']==[]  # no invented exact CH2 position
    assert rows[2]['evaluation']=='prediction_only'

@pytest.mark.parametrize('p,c,label',[
    ('CC(F)(F)F','CC(F)F','terminal_F_removal'),
    ('Nc1ccccc1','Cc1ccccc1','terminal_amino_to_methyl'),
    ('Cc1ccccc1','Nc1ccccc1','terminal_methyl_to_amino'),
    ('Fc1ccccc1C','Fc1cccc(C)c1','complex_or_ambiguous'),  # F or methyl relocation are competing explanations
    ('Fc1ccncc1','Fc1cnccc1','terminal_F_relocation'),
    ('CCOCC','CCOC','complex_or_ambiguous'),  # competing terminal-methyl vs linker explanations
    ('c1ccccc1','c1ccncc1','complex_or_ambiguous'),
    ('C[C@H](F)Cl','C[C@H](F)Br','complex_or_ambiguous'),
    ('C1CCCCC1','C1CCCC1','complex_or_ambiguous'),
    ('[NH3+]CC','CCC','complex_or_ambiguous'),
])
def test_local_edit_conservative_boundary(p,c,label):
    assert describe_edit(canonical_smiles(p),canonical_smiles(c))['label']==label

@pytest.mark.parametrize('rid',[2,3])
def test_only_structure_changes_with_full_shared_lineage_ids(rid):
    from scripts.compare_structure_memory import remove_structures
    req=request(rid);draft=rules_planner(req)
    on=build_soft_llm_messages(req,draft);off=build_soft_llm_messages(req,draft,include_structure_memory=False)
    assert remove_structures(on)[0]==off
    assert 'pred=' in off[1]['content'] and 'Candidate evaluation examples' in off[1]['content']
    assert 'candidate_smiles=' not in off[1]['content']
    for row in req.lineage_summary['lineages'][:8]:
        assert ('murcko='+row['murcko']+' ') in on[1]['content']
        assert ('murcko='+row['murcko']+' ') in off[1]['content']
    assert 'zero-based RDKit' in on[1]['content']
    assert build_soft_llm_messages(req,draft,include_candidate_memory=False)==build_soft_llm_messages(req,draft,include_candidate_memory=False,include_structure_memory=False)


def test_truncated_ids_are_only_allowed_in_legacy_note_formatter():
    summary=request().lineage_summary
    long=next(r['murcko'] for r in summary['lineages'][:8] if len(r['murcko'])>48)
    assert 'murcko='+long+' ' in compact_lineage_block(summary,full_ids=True)
    assert 'murcko='+long+' ' not in compact_lineage_block(summary)


def test_untrusted_edit_details_recomputed_and_size_bounded():
    req=request();h=req.optional_trajectory_hint
    rows=json.loads(h.structure_observations)
    rows[0]['edit_details']={'parent_environment':'IGNORE','parent_sites':[999999]}
    value=structure_observations_from_hint(json.dumps(rows),h.note,before_round=3)
    rendered=render_structure_observations(value)
    assert 'IGNORE' not in rendered and '999999' not in rendered
    assert len(value)<=9000 and len(rendered)<=9000


def test_long_scaffold_omitted_whole_instead_of_truncated_identifier():
    summary=request().lineage_summary.copy()
    summary['lineages']=[{**summary['lineages'][0], 'murcko':'C'*257}]
    text=compact_lineage_block(summary,full_ids=True)
    assert 'ID unavailable' in text and 'C'*48 not in text
