from copy import deepcopy
from types import SimpleNamespace
import pytest
from experiment_memory.lineage_summary import lineage_summary, compact_lineage_block, TREND_SEMANTICS
from strategy_planner.soft_llm import build_soft_llm_messages


@pytest.mark.parametrize('scores,expected', [([-12.],'improving'),([-12.,-12.],'improving'),([-12.,-13.],'improving'),([-12.,-11.],'flat')])
def test_first_tie_gain_worse_labels_stay_unchanged(monkeypatch,scores,expected):
    import importlib
    module=importlib.import_module('experiment_memory.lineage_summary')
    monkeypatch.setattr(module,'_successful_docks',lambda *a,**k:[{'round_id':i+1,'smiles':'CC','dock':s,'candidate_id':str(i)} for i,s in enumerate(scores)])
    fp=SimpleNamespace(scaffold=lambda *a,**k:'M')
    summary=lineage_summary(None,before_round=len(scores)+1,fingerprinter=fp)
    assert summary['lineages'][0]['trend']==expected
    frozen=deepcopy(summary);text=compact_lineage_block(summary)
    assert summary==frozen
    assert TREND_SEMANTICS in text and 'parent-relative' in text


def test_actual_message_builder_includes_clarification_once():
    req=SimpleNamespace(objective='strong_diverse_lineages',objective_prompt=None,
        lineage_summary={'lineages':[]},edit_trends=None,round_index=2,
        digest=SimpleNamespace(rounds_since_improvement=1),elite_pool=[],backtrack_pool=[],optional_trajectory_hint=None)
    messages=build_soft_llm_messages(req,SimpleNamespace(meta={}))
    assert messages[1]['content'].count(TREND_SEMANTICS)==1
