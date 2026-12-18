"""Hard chemotype bans for QED-pen selection / explore."""

from __future__ import annotations

from strategy_planner.chemotype_bans import (
    DEFAULT_QED_PEN_HARD_BAN_SMARTS,
    banned_smarts_hit,
    filter_banned_chemotypes,
    resolve_hard_ban_smarts,
)
from strategy_planner.rules import QED_PEN_ESCAPE_EXPLORE_INSTRUCTION


def test_defaults_include_sulfonamide_and_adamantane():
    assert any("S(=O)(=O)" in s for s in DEFAULT_QED_PEN_HARD_BAN_SMARTS)
    assert any("C1C2CC3CC1CC" in s for s in DEFAULT_QED_PEN_HARD_BAN_SMARTS)


def test_resolve_uses_config_override():
    custom = ["c1ccccc1"]
    assert resolve_hard_ban_smarts({"hard_ban_smarts": custom}) == custom
    assert resolve_hard_ban_smarts({}) == list(DEFAULT_QED_PEN_HARD_BAN_SMARTS)


def test_sulfonamide_hit():
    # Simple aryl sulfonamide
    smi = "Cc1ccc(S(=O)(=O)Nc2ccccc2)cc1"
    hit = banned_smarts_hit(smi, DEFAULT_QED_PEN_HARD_BAN_SMARTS)
    assert hit is not None
    assert "S(=O)(=O)" in hit


def test_adamantane_hit():
    # 1-adamantanamine
    smi = "NC12CC3CC(CC(C3)C1)C2"
    hit = banned_smarts_hit(smi, DEFAULT_QED_PEN_HARD_BAN_SMARTS)
    assert hit is not None


def test_clean_chemotype_passes():
    # Leader-like fused core fragment without SO2N / adamantane
    smi = "Cc1cccc(C)c1"
    assert banned_smarts_hit(smi, DEFAULT_QED_PEN_HARD_BAN_SMARTS) is None


def test_filter_banned_chemotypes_drops_hits():
    scored = [
        {"candidate_id": "ok", "canonical_smiles": "CCO"},
        {
            "candidate_id": "bad",
            "canonical_smiles": "Cc1ccc(S(=O)(=O)Nc2ccccc2)cc1",
        },
    ]
    kept, info = filter_banned_chemotypes(
        scored, smarts_list=DEFAULT_QED_PEN_HARD_BAN_SMARTS
    )
    assert len(kept) == 1
    assert kept[0]["candidate_id"] == "ok"
    assert info["n_skipped"] == 1


def test_explore_instruction_pushes_diverse_scaffolds():
    text = QED_PEN_ESCAPE_EXPLORE_INSTRUCTION.lower()
    assert "murcko" in text
    assert "different" in text or "distinct" in text
    assert "adamantyl" in text
    assert "toy" in text or "mono-ring" in text
    assert "f = f2 + 10*(1-qed)" in text or "1-qed" in text
