"""Mode quality gate: do not force weak explore proposals into docking seats."""

from docking_selection.fingerprints import FingerprintSpec, Fingerprinter
from docking_selection.selector import PortfolioSelector, SelectionConfig

FP = Fingerprinter()


def row(cid, smiles, score):
    return {
        "proposal_id": "p_" + cid,
        "proposal": {"smiles": smiles, "parent_id": None, "hypothesis": ""},
        "candidate_id": cid,
        "canonical_smiles": FP.canonical(smiles),
        "eligible": True,
        "status": "eligible",
        "reasons": [],
        "properties": {},
        "prediction": {
            "score": score,
            "endpoint": "F2_docking_score",
            "units": "kcal/mol",
            "direction": "minimize",
        },
    }


def generation(assignment):
    by_mode = {}
    for candidate, mode in assignment:
        by_mode.setdefault(mode, []).append(
            {
                "smiles": candidate["canonical_smiles"],
                "parent_seed_id": "seed_" + mode,
                "mode": mode,
                "note": "",
            }
        )
    return {
        "proposals": [],
        "usage": {},
        "designer_responses": [
            {
                "round_id": 1,
                "seed_id": "seed_" + mode,
                "mode": mode,
                "candidates": found,
                "meta": {},
            }
            for mode, found in by_mode.items()
        ],
    }


def test_explore_quality_gate_reallocates_weak_seats_to_local():
    local_best = row("local_best", "CC(=O)Oc1ccccc1C(=O)O", -12.0)  # aspirin
    explore_ok = row("explore_ok", "CC(=O)Nc1ccc(O)cc1", -11.0)  # paracetamol
    explore_weak1 = row("explore_weak1", "CCO", -1.0)
    explore_weak2 = row("explore_weak2", "CCN", -1.1)
    explore_weak3 = row("explore_weak3", "CCC", -1.2)
    local_ok = row("local_ok", "CC(C)Cc1ccc(C(C)C(=O)O)cc1", -10.5)  # ibuprofen
    scored = [
        local_best,
        explore_ok,
        explore_weak1,
        explore_weak2,
        explore_weak3,
        local_ok,
    ]
    assignment = [
        (local_best, "local"),
        (local_ok, "local"),
        (explore_ok, "explore"),
        (explore_weak1, "explore"),
        (explore_weak2, "explore"),
        (explore_weak3, "explore"),
    ]
    config = SelectionConfig(
        w_potency=1.0,
        w_diversity=0.0,
        w_novelty=0.0,
        max_similarity=1.0,
        max_per_scaffold=None,
        mode_allocation={"local": 0.4, "explore": 0.6},
        mode_quality_top_fraction={"explore": 0.34},  # keep ~1 of 4 explores
        require_dockable=False,
        exclude_reference_members=False,
    )
    selector = PortfolioSelector(FingerprintSpec(), config, reference=None, dockability=None)
    picks, report = selector.select_detailed(
        scored, 4, {"generation": generation(assignment)}
    )
    ids = [p["candidate_id"] for p in picks]
    assert "explore_ok" in ids
    assert "local_best" in ids
    assert "explore_weak1" not in ids
    assert "explore_weak2" not in ids
    assert "explore_weak3" not in ids
    # Prefer leaving a seat empty over docking a gated-out explore.
    assert len(ids) == 3
    gate = report.get("mode_quality_gate") or {}
    assert gate.get("reallocated_to_local") or gate.get("gated_out")
