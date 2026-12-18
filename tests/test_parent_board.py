"""Parent board + allocation journal + soft-LLM board validation."""

from __future__ import annotations

import json
from pathlib import Path

from experiment_memory.allocation_journal import (
    close_open_allocations,
    compact_allocation_memory_block,
    open_allocation,
    parent_memory_stats,
    score_parent_children,
)
from strategy_planner.parent_board import build_parent_board, board_smiles_set
from strategy_planner.schemas import (
    Budgets,
    Digest,
    EliteMolecule,
    HumanObjective,
    ModeCounts,
    NoveltyPolicy,
    PlannerRequest,
    PlannerResponse,
    RoundSpec,
    WorkerPacket,
)
from strategy_planner.soft_llm import apply_soft_llm_overlay, parse_soft_knob_decision
from strategy_planner.strategist import StrategyDecision, apply_parent_board_picks


def _request(*, rsi: int = 5, elites=None) -> PlannerRequest:
    elites = elites or [
        EliteMolecule(
            seed_id="e1",
            smiles="CCO",
            dock=-9.5,
            short_label="elite",
        ),
        EliteMolecule(
            seed_id="e2",
            smiles="CCN",
            dock=-9.2,
            short_label="incubate:near",
            mode="explore",
        ),
        EliteMolecule(
            seed_id="e3",
            smiles="CCC",
            dock=-8.0,
            short_label="far",
        ),
    ]
    return PlannerRequest(
        round_id="r1",
        round_index=5,
        human_objective=HumanObjective(soft_threshold=-12.5),
        budgets=Budgets(
            max_propose=50, max_dock_k=10, max_rounds=40, rounds_remaining=30
        ),
        elite_pool=elites,
        digest=Digest(rounds_since_improvement=rsi, best_dock_so_far=-9.5),
        parent_board_enabled=True,
        parent_board_focus_k=2,
        allocation_memory_enabled=True,
    )


def test_build_parent_board_on_plateau():
    req = _request(rsi=5)
    board = build_parent_board(req, max_rows=16)
    assert board.plateau is True
    assert board.rows
    smiles = {r.smiles for r in board.rows}
    assert "CCO" in smiles
    assert any(r.role == "incubate" for r in board.rows)


def test_build_parent_board_skips_when_not_plateau():
    req = _request(rsi=0)
    board = build_parent_board(req)
    assert board.plateau is False
    assert board.rows == []


def test_allocation_journal_open_close(tmp_path: Path):
    open_allocation(
        tmp_path,
        round_id=3,
        focus_parents=["CCO"],
        focus_seed_ids=["e1"],
        stance="exploit_lineage",
        run_best_f=-9.5,
    )
    # Fake candidates: child of e1 with better F via strong dock + high QED ethanol-like
    # Use benzene with good dock for deterministic QED path.
    parent = "c1ccccc1"
    open_allocation(
        tmp_path,
        round_id=4,
        focus_parents=[parent],
        focus_seed_ids=["seed_benz"],
        run_best_f=-5.0,
    )
    cand = tmp_path / "round_004" / "candidates.csv"
    cand.parent.mkdir(parents=True, exist_ok=True)
    # dock=-8, qed(benzene)~0.45 → f ≈ -8 + 10*0.55 ≈ -2.5 (worse than -5 best? )
    # Use a high-QED parent/child: CCO qed high.
    open_allocation(
        tmp_path,
        round_id=5,
        focus_parents=["CCO"],
        focus_seed_ids=["seed_etoh"],
        run_best_f=-1.0,
    )
    cand = tmp_path / "round_005" / "candidates.csv"
    cand.parent.mkdir(parents=True, exist_ok=True)
    cand.write_text(
        "proposal_id,candidate_id,original_smiles,canonical_smiles,parent_id,hypothesis,"
        "status,docking_status,docking_score\n"
        "p1,c1,CCO,CCO,seed_etoh,enum_edits,eligible,completed,-9.0\n",
        encoding="utf-8",
    )
    closed = close_open_allocations(
        tmp_path,
        closed_round=5,
        candidates_csv=cand,
        parent_f_lookup={"CCO": -2.0},
        run_best_f=-1.0,
    )
    # Round 5 open should remain; rounds 3 and 4 close.
    assert any(r.get("opened_round") == 3 for r in closed)
    assert any(r.get("opened_round") == 4 for r in closed)
    # Close round 5 against a later closed_round
    closed2 = close_open_allocations(
        tmp_path,
        closed_round=6,
        candidates_csv=cand,
        parent_f_lookup={"CCO": -2.0},
        run_best_f=-1.0,
    )
    assert closed2
    row = closed2[0]
    assert row.get("outcome") in {
        "improved_best",
        "improved_parent",
        "near_miss",
        "flat",
        "worse",
    }
    stats = parent_memory_stats(tmp_path)
    assert "CCO" in stats
    block = compact_allocation_memory_block(tmp_path)
    assert "Allocation memory" in block


def test_score_parent_children_improved_best():
    # Child with strong dock; run_best_f set so F clearly improves.
    out = score_parent_children(
        [
            {
                "docking_score": "-12.0",
                "canonical_smiles": "CCO",
            }
        ],
        parent_smiles="CCO",
        parent_f=-1.0,
        run_best_f=-1.0,
    )
    assert out["outcome"] == "improved_best"
    assert out["n_docked_children"] == 1
    assert out["best_child_f"] is not None
    assert out["best_child_f"] < -1.0


def test_soft_llm_rejects_off_board_focus_parents():
    decision, reasons = parse_soft_knob_decision(
        json.dumps(
            {
                "stance": "balanced",
                "focus_parents": ["NOT_ON_BOARD"],
                "rationale_short": "x",
            }
        ),
        board_smiles={"CCO", "CCN"},
        focus_k=2,
    )
    assert decision is None
    assert reasons


def test_soft_llm_accepts_on_board_focus_parents():
    decision, reasons = parse_soft_knob_decision(
        json.dumps(
            {
                "stance": "exploit_lineage",
                "focus_parents": ["CCO", "CCN"],
                "tool_prefer_parents": {"enum_edits": ["CCO"]},
                "rationale_short": "deepen near-best",
            }
        ),
        board_smiles={"CCO", "CCN", "CCC"},
        focus_k=2,
    )
    assert reasons == []
    assert decision is not None
    assert decision.focus_parents == ["CCO", "CCN"]
    assert decision.tool_prefer_parents["enum_edits"] == ["CCO"]


def test_strip_banned_scaffold_parents_drops_champ():
    from strategy_planner.parent_board import strip_banned_scaffold_parents

    champ = "CC(=O)Oc1ccccc1C(=O)O"  # aspirin (Murcko ≈ benzene)
    # Distinct scaffold (not phenyl): morpholine
    other = "C1COCCN1"
    kept, dropped = strip_banned_scaffold_parents(
        [champ, other, champ],
        ban_keys=None,
        champ_smiles=champ,
    )
    assert champ in dropped
    assert champ not in kept
    assert other in kept


def test_apply_parent_board_picks_strips_leader_on_high_rsi():
    """High-RSI qed-pen: champ must leave focus_parents / tool prefer."""
    champ = "CC(=O)Oc1ccccc1C(=O)O"
    other = "CCN"
    req = _request(
        rsi=20,
        elites=[
            EliteMolecule(
                seed_id="champ",
                smiles=champ,
                dock=-10.5,
                short_label="elite",
            ),
            EliteMolecule(
                seed_id="e2",
                smiles=other,
                dock=-9.0,
                short_label="alt",
            ),
        ],
    )
    req = req.model_copy(
        update={
            "objective_prompt": "f2_qed_pen optimize f = F2 + 10*(1-QED)",
            "qed_polish_rounds": 6,
            "plateau_deepen_max_rsi": 12,
            "parent_board": {
                "plateau": True,
                "run_best_f": -10.5,
                "rows": [
                    {
                        "smiles": champ,
                        "role": "elite",
                        "f": -10.5,
                        "n_focus_tries": 0,
                    },
                    {
                        "smiles": other,
                        "role": "near_best",
                        "f": -9.0,
                        "n_focus_tries": 0,
                    },
                ],
            },
        }
    )
    workers = [
        WorkerPacket(
            worker_id="W01",
            mode="local",
            seed_id="champ",
            smiles=champ,
            instruction="local SAR",
            n_propose=5,
            sim_to_parent=(0.4, 0.7),
        ),
    ]
    resp = PlannerResponse(
        round_id="r1",
        round_spec=RoundSpec(
            n_propose=5,
            mix=ModeCounts(local=1, diverse=0, explore=0),
            dock_k=10,
            novelty=NoveltyPolicy(),
        ),
        workers=workers,
        meta={},
    )
    decision = StrategyDecision(
        stance="diversify",
        focus_parents=[champ, other],
        tool_prefer_parents={"enum_edits": [champ, other]},
        avoid_lineage_ids=[],
        tool_budgets=[],
    )
    out = apply_parent_board_picks(req, resp, decision)
    applied = (out.meta or {}).get("strategy_decision") or {}
    focus = applied.get("focus_parents") or []
    prefer = (applied.get("tool_prefer_parents") or {}).get("enum_edits") or []
    assert champ not in focus
    assert champ not in prefer
    assert other in focus or other in prefer
    assert (out.meta or {}).get("parent_board_applied", {}).get("ban_leader") is True


def test_sanitize_drops_stale_focus_and_backfills():
    from strategy_planner.parent_board import (
        ParentBoard,
        ParentBoardRow,
        sanitize_focus_parent_picks,
    )

    board = ParentBoard(
        plateau=True,
        run_best_f=-9.0,
        rows=[
            ParentBoardRow(
                smiles="CCO",
                role="niche",
                f=-9.0,
                n_focus_tries=4,
                last_outcome="flat",
            ),
            ParentBoardRow(
                smiles="CCN",
                role="incubate",
                f=-8.5,
                n_focus_tries=0,
                last_outcome=None,
            ),
            ParentBoardRow(
                smiles="CCC",
                role="near_best",
                f=-8.8,
                n_focus_tries=2,
                last_outcome="near_miss",
            ),
        ],
    )
    cleaned, dropped = sanitize_focus_parent_picks(
        board, ["CCO", "CCC"], focus_k=2
    )
    assert "CCO" in dropped
    assert "CCO" not in cleaned
    assert "CCC" in cleaned  # near_miss kept
    assert "CCN" in cleaned  # untried backfill
    assert len(cleaned) == 2


def test_soft_llm_replaces_stale_focus_parents():
    from strategy_planner.parent_board import ParentBoard, ParentBoardRow

    board = ParentBoard(
        plateau=True,
        run_best_f=-9.0,
        rows=[
            ParentBoardRow(
                smiles="CCO",
                role="elite",
                f=-9.0,
                n_focus_tries=3,
                last_outcome="worse",
            ),
            ParentBoardRow(
                smiles="CCN",
                role="backtrack",
                f=-7.0,
                n_focus_tries=0,
            ),
        ],
    )
    decision, reasons = parse_soft_knob_decision(
        json.dumps(
            {
                "stance": "diversify",
                "focus_parents": ["CCO"],
                "rationale_short": "escape",
            }
        ),
        board_smiles={"CCO", "CCN"},
        parent_board=board,
        focus_k=2,
    )
    assert reasons == []
    assert decision is not None
    assert "CCO" not in decision.focus_parents
    assert "CCN" in decision.focus_parents


def test_apply_parent_board_picks_assigns_locals():
    req = _request(rsi=5)
    board = build_parent_board(req)
    req = req.model_copy(update={"parent_board": board.model_dump(mode="json")})
    workers = [
        WorkerPacket(
            worker_id="W01",
            mode="local",
            seed_id="old",
            smiles="CCCC",
            instruction="local SAR",
            n_propose=5,
            sim_to_parent=(0.4, 0.7),
        ),
        WorkerPacket(
            worker_id="W02",
            mode="local",
            seed_id="old2",
            smiles="CCCCC",
            instruction="local SAR",
            n_propose=5,
            sim_to_parent=(0.4, 0.7),
        ),
        WorkerPacket(
            worker_id="W03",
            mode="explore",
            seed_id=None,
            smiles=None,
            instruction="explore",
            n_propose=5,
        ),
    ]
    resp = PlannerResponse(
        round_id="r1",
        round_spec=RoundSpec(
            n_propose=15,
            mix=ModeCounts(local=2, diverse=0, explore=1),
            dock_k=10,
            novelty=NoveltyPolicy(),
        ),
        workers=workers,
        meta={},
    )
    decision = StrategyDecision(
        stance="exploit_lineage",
        focus_parents=["CCO", "CCN"],
        explore_parents=["CCC"],
        tool_prefer_parents={"enum_edits": ["CCO"]},
        tool_budgets=[],
    )
    out = apply_parent_board_picks(req, resp, decision)
    locals_ = [w for w in out.workers if w.mode == "local"]
    assert {w.smiles for w in locals_} == {"CCO", "CCN"}
    explores = [w for w in out.workers if w.mode == "explore"]
    assert explores[0].smiles == "CCC"


def test_apply_soft_overlay_keeps_board_picks():
    req = _request(rsi=5)
    board = build_parent_board(req)
    req = req.model_copy(update={"parent_board": board.model_dump(mode="json")})
    draft = PlannerResponse(
        round_id="r1",
        round_spec=RoundSpec(
            n_propose=5,
            mix=ModeCounts(local=1, diverse=0, explore=0),
            dock_k=10,
            novelty=NoveltyPolicy(),
        ),
        workers=[
            WorkerPacket(
                worker_id="W01",
                mode="local",
                seed_id="e1",
                smiles="CCO",
                instruction="local",
                n_propose=5,
                sim_to_parent=(0.4, 0.7),
            )
        ],
        meta={},
    )
    text = json.dumps(
        {
            "stance": "balanced",
            "focus_parents": ["CCO"],
            "worker_instructions": {"W01": "Deepen ethanol-like parent with Me/F edits for f."},
            "rationale_short": "near best",
        }
    )
    polished, reasons = apply_soft_llm_overlay(draft, text, request=req)
    assert reasons == []
    assert polished is not None
    proposal = (polished.meta or {}).get("soft_knob_proposal") or {}
    # Soft pick is kept; sanitize may backfill up to parent_board_focus_k.
    focus = proposal.get("focus_parents") or []
    assert focus[0] == "CCO"
    assert len(focus) <= 2


def test_board_smiles_set():
    req = _request(rsi=5)
    board = build_parent_board(req)
    assert "CCO" in board_smiles_set(board)
    assert "CCO" in board_smiles_set(board.model_dump(mode="json"))


def test_run_strategist_preserves_recovery_parent_in_enum_execution(tmp_path):
    from strategy_planner.qed_pen_escape import upsert_qed_recovery_parents
    from strategy_planner.strategist import run_strategist
    from strategy_planner.tool_plan import ToolCaps

    request = _request(rsi=5).model_copy(update={"objective_prompt": "f2_qed_pen"})
    board = build_parent_board(request).model_dump(mode="json")
    board["_run_dir"] = str(tmp_path)
    request = request.model_copy(update={"parent_board": board})
    upsert_qed_recovery_parents(tmp_path, ["CCN"], ttl=3)

    response = PlannerResponse(
        round_id="r1",
        round_spec=RoundSpec(
            n_propose=5,
            mix=ModeCounts(local=1, diverse=0, explore=0),
            dock_k=5,
            novelty=NoveltyPolicy(),
        ),
        workers=[WorkerPacket(
            worker_id="W01", mode="local", seed_id="e1", smiles="CCO",
            instruction="local", n_propose=5, sim_to_parent=(0.4, 0.7),
        )],
    )

    _, planned, decision = run_strategist(
        request, response, tool_caps=ToolCaps(enabled={"enum_edits": True}, on_plateau=True)
    )
    assert "CCN" in planned.meta["focus_parent_actions"]
    enum = next(b for b in decision.tool_budgets if b.name == "enum_edits")
    assert "CCN" in enum.args["focus_parents"]
    assert "CCN" in enum.args["prefer_parents"]
    assert planned.meta["strategy_decision"]["tool_budgets"][0] == enum.model_dump(mode="json")


def test_allocation_feedback_uses_raw_docking_for_underlimit():
    from docking_selection.optimization_metric import OptimizationMetric

    child = {"docking_score": -12.3, "canonical_smiles": "CCO"}
    out = score_parent_children(
        [child], parent_smiles="CCN", parent_f=-12.0, run_best_f=-12.6,
        metric=OptimizationMetric(kind="docking"),
    )
    assert out["best_child_f"] == -12.3
    assert out["outcome"] == "improved_parent"
