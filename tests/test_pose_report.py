"""Unit tests for ProLIF pose report formatting / injection (ProLIF optional)."""

from __future__ import annotations

import json
from pathlib import Path
import pytest

from docking_selection.pose_report import (
    append_pose_text_to_instruction,
    diff_pose_reports,
    format_pose_report_text,
    inject_pose_reports_into_workers,
    pose_report_path,
    write_pose_report,
)


def _ok_report(**extra):
    base = {
        "schema_version": 1,
        "status": "ok",
        "score": -13.7,
        "smiles": "CCO",
        "interactions": {
            "Hydrophobic": ["TRP247", "LEU123"],
            "HBAcceptor": ["LYS79"],
            "VdWContact": ["VAL245"],
        },
        "counts": {"Hydrophobic": 2, "HBAcceptor": 1, "VdWContact": 1},
    }
    base.update(extra)
    return base


def test_format_pose_report_text_includes_score_and_contacts():
    text = format_pose_report_text(_ok_report())
    assert text.startswith("Pose IFP (dock=-13.7):")
    assert "Hydrophobic:TRP247,LEU123" in text
    assert "HBAcceptor:LYS79" in text


def test_format_pose_report_text_marks_missing_hbonds():
    report = _ok_report(
        interactions={"Hydrophobic": ["TRP247"]},
        counts={"Hydrophobic": 1},
    )
    text = format_pose_report_text(report)
    assert "HBond:none" in text


def test_format_pose_report_text_empty_on_failed():
    assert format_pose_report_text({"status": "failed"}) == ""
    assert format_pose_report_text(None) == ""


def test_format_respects_max_chars():
    residues = [f"RES{i}" for i in range(40)]
    text = format_pose_report_text(
        _ok_report(interactions={"Hydrophobic": residues}),
        max_chars=40,
    )
    assert len(text) <= 40
    assert text.endswith("…")


def test_diff_pose_reports_gained_and_lost():
    parent = _ok_report(
        interactions={"Hydrophobic": ["TRP247"], "HBAcceptor": ["LYS79"]},
    )
    child = _ok_report(
        interactions={"Hydrophobic": ["TRP247", "LEU123"], "PiStacking": ["HIS70"]},
    )
    delta = diff_pose_reports(parent, child)
    assert delta.startswith("Pose Δ:")
    assert "gained" in delta
    assert "LEU123" in delta or "Hydrophobic@LEU123" in delta
    assert "lost" in delta


def test_append_pose_text_to_instruction():
    out = append_pose_text_to_instruction(
        "Local SAR on elite.",
        _ok_report(),
        parent_report=_ok_report(interactions={"Hydrophobic": ["TRP247"]}),
        include_parent_delta=True,
    )
    assert "Local SAR on elite." in out
    assert "Pose IFP" in out
    assert "Pose Δ:" in out


def test_inject_pose_reports_into_workers_local_only(tmp_path):
    run_dir = tmp_path / "run"
    work = run_dir / "docking" / "abc123"
    work.mkdir(parents=True)
    report = _ok_report()
    pose_report_path(work).write_text(json.dumps(report) + "\n", encoding="utf-8")

    # Patch cache key to constant for the test smiles.
    import docking_selection.pose_report as pr

    def _fake_key(smiles, *_a, **_k):
        return "abc123" if smiles == "CCO" else "missing"

    monkey = pytest.MonkeyPatch()
    monkey.setattr(pr, "docking_cache_key", _fake_key)
    try:
        workers = [
            {"mode": "local", "smiles": "CCO", "instruction": "Grind this elite."},
            {"mode": "explore", "smiles": None, "instruction": "Escape explore."},
        ]
        out = inject_pose_reports_into_workers(
            workers,
            run_dir=run_dir,
            chemistry_signature={},
            docking_signature={},
            settings={"enabled": True, "max_chars": 600, "include_parent_delta": False},
        )
        assert "Pose IFP" in out[0]["instruction"]
        assert out[1]["instruction"] == "Escape explore."

        out_off = inject_pose_reports_into_workers(
            workers,
            run_dir=run_dir,
            chemistry_signature={},
            docking_signature={},
            settings={"enabled": False},
        )
        assert "Pose IFP" not in (out_off[0].get("instruction") or "")
    finally:
        monkey.undo()


def test_inject_supports_worker_packets(tmp_path):
    from strategy_planner.schemas import (
        Budgets,
        Digest,
        HumanObjective,
        ModeCounts,
        NoveltyPolicy,
        PlannerRequest,
        PlannerResponse,
        RoundSpec,
        WorkerPacket,
    )
    from strategy_planner.strategist import StrategyDecision, apply_designer_prompt_templates

    run_dir = tmp_path / "run"
    work = run_dir / "docking" / "key1"
    work.mkdir(parents=True)
    pose_report_path(work).write_text(json.dumps(_ok_report()) + "\n", encoding="utf-8")

    import docking_selection.pose_report as pr

    monkey = pytest.MonkeyPatch()
    monkey.setattr(pr, "docking_cache_key", lambda *_a, **_k: "key1")
    try:
        workers = [
            WorkerPacket(
                worker_id=f"W{i+1:02d}",
                seed_id="elite",
                smiles="CCO",
                mode="local",
                instruction="Deep plateau grind.",
                sim_to_parent=(0.4, 0.7),
                n_propose=5,
            )
            for i in range(10)
        ]
        request = PlannerRequest(
            round_id="r1",
            round_index=5,
            human_objective=HumanObjective(soft_threshold=-14.5),
            budgets=Budgets(
                max_propose=50, max_dock_k=16, max_rounds=30, rounds_remaining=20
            ),
            digest=Digest(rounds_since_improvement=8),
            elite_pool=[],
        )
        response = PlannerResponse(
            round_id="r1",
            stop=False,
            round_spec=RoundSpec(
                n_propose=50,
                dock_k=16,
                mix=ModeCounts(local=10, diverse=0, explore=0),
                novelty=NoveltyPolicy(),
            ),
            workers=workers,
            rationale_short="test",
            meta={},
        )
        decision = StrategyDecision(stance="balanced", source="rules")
        out = apply_designer_prompt_templates(
            request,
            response,
            decision,
            pose_report_ctx={
                "run_dir": run_dir,
                "chemistry_signature": {},
                "docking_signature": {},
                "settings": {
                    "enabled": True,
                    "max_chars": 600,
                    "include_parent_delta": False,
                },
            },
        )
        assert "Pose IFP" in (out.workers[0].instruction or "")
        assert out.meta.get("pose_reports_injected") is True
    finally:
        monkey.undo()


def test_beat_vina_config_enables_pose_reports():
    root = Path(__file__).resolve().parents[1]
    path = root / "configs" / "team-beat-vina-hard.json"
    if not path.is_file():
        pytest.skip("local campaign config configs/team-beat-vina-hard.json not present")
    cfg = json.loads(path.read_text())
    pose = cfg["planner"]["pose_reports"]
    assert pose["enabled"] is True
    assert pose["max_chars"] == 600


def test_prolif_integration_on_real_pose_if_available():
    pytest.importorskip("prolif")
    root = Path(__file__).resolve().parents[1]
    run = root / "runs" / "team_f2_beat_vina_hard_11554d4b8b6c"
    if not run.is_dir():
        pytest.skip("beat-vina run not present")
    # Find any docking workdir with poses.sdf
    work = None
    for d in sorted((run / "docking").iterdir()):
        if (d / "poses.sdf").is_file():
            work = d
            break
    if work is None:
        pytest.skip("no poses.sdf in run")
    report = write_pose_report(work, force=True)
    assert report is not None
    assert report["status"] in {"ok", "failed"}
    if report["status"] == "ok":
        assert report.get("interactions")
        text = format_pose_report_text(report)
        assert text.startswith("Pose IFP")
