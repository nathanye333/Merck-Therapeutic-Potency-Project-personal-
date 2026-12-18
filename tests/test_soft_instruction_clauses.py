"""Soft-LLM Designer instructions: per-worker replace with mode/rules fallback."""

from __future__ import annotations

from strategy_planner.soft_llm import parse_soft_knob_decision
from strategy_planner.strategist import (
    InstructionClauses,
    StrategyDecision,
    apply_designer_prompt_templates,
    sanitize_designer_instruction,
    sanitize_instruction_clause,
)
from strategy_planner.schemas import PlannerRequest, PlannerResponse, WorkerPacket


def test_sanitize_keeps_english_clause():
    out = sanitize_instruction_clause(
        "  prefer Me/F swaps; avoid growing HA  "
    )
    assert out == "prefer Me/F swaps; avoid growing HA"


def test_sanitize_rejects_smiles_and_parent_override():
    smiles = "Cc1ccc(-c2nnc3sc(-c4cc(-c5ccccc5)cc5ccccc45)nn23)c(O)c1"
    assert sanitize_instruction_clause(smiles) is None
    assert sanitize_designer_instruction(smiles, mode="local") is None


def test_sanitize_designer_instruction_requires_english():
    assert sanitize_designer_instruction("short", mode="local") is None
    ok = sanitize_designer_instruction(
        "Small local edits of this elite; preserve the core; prefer Me/F swaps; stay in-limit.",
        mode="local",
    )
    assert ok is not None
    assert "Me/F" in ok


def test_parse_soft_knob_includes_worker_instructions():
    text = """{
      "stance": "diversify",
      "focus_lineage_ids": [],
      "avoid_lineage_ids": [],
      "knob_deltas": {},
      "worker_instructions": {
        "W01": "Edit elite A with Me on the outer aryl; preserve oxadiazole; stay in-limit.",
        "W02": "Seek a piperazine amide scaffold escape distinct from biaryl leaders; lean MW."
      },
      "rationale_short": "Spread."
    }"""
    decision, reasons = parse_soft_knob_decision(
        text,
        known_worker_ids={"W01", "W02"},
        worker_modes={"W01": "local", "W02": "explore"},
    )
    assert reasons == []
    assert decision is not None
    assert decision.worker_instructions is not None
    assert "elite A" in decision.worker_instructions["W01"]
    assert "piperazine" in decision.worker_instructions["W02"]


def test_parse_drops_unknown_worker_ids():
    text = """{
      "stance": "balanced",
      "worker_instructions": {
        "W99": "This worker does not exist in the draft plan for this round.",
        "W01": "Edit this elite with small Me/F swaps; preserve the core; stay in-limit."
      },
      "rationale_short": "ok"
    }"""
    decision, reasons = parse_soft_knob_decision(
        text,
        known_worker_ids={"W01"},
        worker_modes={"W01": "local"},
    )
    assert reasons == []
    assert decision is not None
    assert decision.worker_instructions is not None
    assert set(decision.worker_instructions) == {"W01"}


def _mini_response(*, qed_pen: bool = False) -> tuple[PlannerRequest, PlannerResponse]:
    payload: dict = {
        "round_id": "r2",
        "round_index": 2,
        "human_objective": {
            "target": "F2",
            "goal": "test",
            "soft_threshold": -9.5 if qed_pen else -14.0,
        },
        "budgets": {
            "max_propose": 10,
            "max_dock_k": 10,
            "max_rounds": 10,
            "rounds_remaining": 8,
        },
        "elite_pool": [],
        "digest": {"rounds_since_improvement": 2, "avoid_smarts": []},
    }
    if qed_pen:
        payload["objective"] = "f2_qed_pen"
        payload["objective_prompt"] = "f2_qed_pen soft_threshold f<=-12.5"
    req = PlannerRequest.model_validate(payload)
    workers = [
        WorkerPacket(
            worker_id="W01",
            mode="local",
            n_propose=2,
            smiles="CCO",
            seed_id="e1",
            dock=-12.0,
            sim_to_parent=(0.4, 0.7),
            instruction="Niche-local SAR on this distant elite.",
        ),
        WorkerPacket(
            worker_id="W02",
            mode="local",
            n_propose=2,
            smiles="CCN",
            seed_id="e2",
            dock=-11.5,
            sim_to_parent=(0.4, 0.7),
            instruction="Niche-local SAR on this distant elite.",
        ),
        WorkerPacket(
            worker_id="W03",
            mode="explore",
            n_propose=2,
            smiles=None,
            seed_id=None,
            instruction="Broader F2 chemotypes; prefer new scaffolds.",
        ),
    ]
    resp = PlannerResponse.model_validate(
        {
            "round_id": "r2",
            "stop": False,
            "rationale_short": "test",
            "meta": {},
            "round_spec": {
                "n_propose": 6,
                "dock_k": 6,
                "mix": {"local": 2, "diverse": 0, "explore": 1},
                "local_sim_to_parent": [0.4, 0.7],
            },
            "workers": [w.model_dump(mode="json") for w in workers],
        }
    )
    return req, resp


def test_apply_replaces_per_worker_distinctly():
    req, resp = _mini_response()
    decision = StrategyDecision(
        stance="diversify",
        worker_instructions={
            "W01": (
                "Edit ethanol parent with Me on carbon; keep OH; small local SAR; stay in-limit."
            ),
            "W02": (
                "Edit ethylamine parent; try amide capping of NH2; preserve chain; stay in-limit."
            ),
            "W03": (
                "Invent a new pyridine-piperazine Murcko unrelated to biaryl leaders; lean HA."
            ),
        },
        source="llm_soft_knob",
    )
    out = apply_designer_prompt_templates(req, resp, decision)
    by_id = {w.worker_id: w for w in out.workers}
    assert "ethanol" in (by_id["W01"].instruction or "")
    assert "ethylamine" in (by_id["W02"].instruction or "")
    assert "pyridine-piperazine" in (by_id["W03"].instruction or "")
    assert by_id["W01"].instruction != by_id["W02"].instruction
    flags = out.meta["designer_prompt_flags"]
    assert flags["soft_worker_instructions_hits"] == 3
    assert flags["soft_designer_instructions_replaced"] == 3


def test_apply_falls_back_to_mode_then_rules():
    req, resp = _mini_response(qed_pen=True)
    decision = StrategyDecision(
        stance="balanced",
        worker_instructions={
            # Invalid SMILES-like → ignored for W01
            "W01": "Cc1ccc(-c2nnc3sc(-c4ccccc4)nn23)c(O)c1",
        },
        designer_instructions=InstructionClauses(
            explore=(
                "Seek a lean heterocyclic scaffold escape distinct from run-best; stay in-limit."
            ),
        ),
        source="llm_soft_knob",
    )
    out = apply_designer_prompt_templates(req, resp, decision)
    by_id = {w.worker_id: w for w in out.workers}
    # W01 invalid worker instr → rules template kept
    assert "Niche-local SAR" in (by_id["W01"].instruction or "")
    # W03 uses mode-level explore fallback
    assert "heterocyclic scaffold escape" in (by_id["W03"].instruction or "")
    flags = out.meta["designer_prompt_flags"]
    assert flags["soft_mode_replace_enabled"] is True
    assert flags["soft_worker_instructions_hits"] == 0
    assert flags["soft_designer_instructions_mode_hits"] == 1
    assert flags["soft_instruction_rules_fallback"] >= 1


def test_legacy_mode_full_instructions_still_work():
    req, resp = _mini_response(qed_pen=True)
    decision = StrategyDecision(
        stance="diversify",
        designer_instructions=InstructionClauses(
            local=(
                "Edit this elite with small Me/F/OH swaps; preserve the core; "
                "do not grow heavy atoms; stay druglike and in-limit."
            ),
            explore=(
                "Invent a new Murcko scaffold unrelated to the run-best; "
                "prefer lean heterocycles; stay under MW≤500 / HA≤36."
            ),
        ),
        source="llm_soft_knob",
    )
    out = apply_designer_prompt_templates(req, resp, decision)
    local = next(w for w in out.workers if w.worker_id == "W01")
    explore = next(w for w in out.workers if w.worker_id == "W03")
    assert local.instruction and local.instruction.startswith("Edit this elite")
    assert explore.instruction and explore.instruction.startswith("Invent a new Murcko")
    # Both locals share mode-level text when no per-worker map
    other = next(w for w in out.workers if w.worker_id == "W02")
    assert local.instruction == other.instruction


def test_non_qed_keeps_rules_when_mode_soft_present():
    """Raw-docking runs must not let QED-flavored mode soft overwrite worker SAR."""
    req, resp = _mini_response(qed_pen=False)
    decision = StrategyDecision(
        stance="diversify",
        designer_instructions=InstructionClauses(
            local=(
                "Focus on local SAR to improve QED and docking. Prioritize reducing "
                "rotatable bonds and MW while maintaining the core scaffold."
            ),
            explore=(
                "Invent new scaffolds with high QED; use scaffold_hop for larger jumps."
            ),
        ),
        source="llm_soft_knob",
    )
    out = apply_designer_prompt_templates(req, resp, decision)
    by_id = {w.worker_id: w for w in out.workers}
    assert "Niche-local SAR" in (by_id["W01"].instruction or "")
    assert "Niche-local SAR" in (by_id["W02"].instruction or "")
    # Explore may still get rules plateau rewrite; must not get mode soft QED text.
    assert "high QED" not in (by_id["W03"].instruction or "")
    assert "improve QED" not in (by_id["W01"].instruction or "")
    assert "improve QED" not in (by_id["W02"].instruction or "")
    flags = out.meta["designer_prompt_flags"]
    assert flags["soft_mode_replace_enabled"] is False
    assert flags["soft_designer_instructions_mode_hits"] == 0
    assert flags["soft_designer_instructions_replaced"] == 0


def test_reassigned_parent_gets_mode_fallback(monkeypatch):
    from strategy_planner import strategist

    request, draft = _mini_response(qed_pen=True)
    decision = StrategyDecision(
        stance="balanced",
        worker_instructions={
            "W01": "Edit the ethanol parent with small alkyl substitutions.",
            "W02": "Edit the ethylamine parent with small amide substitutions.",
        },
        designer_instructions=InstructionClauses(local="Vary substituents while preserving the parent core."),
    )
    draft = draft.model_copy(update={"meta": {"soft_knob_proposal": decision.model_dump()}})
    changed = draft.workers[0].model_copy(update={"seed_id": "new", "smiles": "CCC"})
    reassigned = draft.model_copy(update={"workers": [changed, *draft.workers[1:]]})
    monkeypatch.setattr(strategist, "apply_stance_to_workers", lambda *args: reassigned)

    _, final, _ = strategist.run_strategist(request, draft)

    assert final.workers[0].instruction == decision.designer_instructions.local
    assert final.workers[1].instruction == decision.worker_instructions["W02"]
