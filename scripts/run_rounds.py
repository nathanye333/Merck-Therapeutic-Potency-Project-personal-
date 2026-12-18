#!/usr/bin/env python3
"""Run multiple live workflow rounds on one run_id and print metrics + agent traces.

Starter seeds come from ``round.seeds`` / ``round.seeds_file`` in the config
(see ``configs/starting-seeds.example.json``), or override with ``--seeds-file``.

Example:
  python scripts/run_rounds.py --config configs/team-30-rounds.example.json --rounds 5 --env-file .env
  python scripts/run_rounds.py --config configs/team-30-rounds.example.json --rounds 5 \\
      --seeds-file configs/starting-seeds.local.json --env-file .env
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
# Repo root on path when invoked as scripts/run_rounds.py
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from docking_selection.analysis import write_round_analysis  # noqa: E402
from strategy_planner.backtrack_archive import (  # noqa: E402
    ARCHIVE_FILE,
    load_backtrack_archive,
    records_from_analysis_ranking,
    update_backtrack_archive,
    write_backtrack_archive,
)
from workflow_controller.__main__ import (  # noqa: E402
    _fresh_run,
    load_analysis,
    load_config,
    load_seeds_file,
)
from workflow_controller.controller import run_round  # noqa: E402
from workflow_controller.state import write_json  # noqa: E402
from workflow_controller.terminal import TerminalOutput, terminal_stream  # noqa: E402


def _load(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _write_underlimit_reserve_outcomes(directory: Path, analysis: dict) -> None:
    selection = analysis.get("selection") or {}
    reserved = [
        (policy, block.get("prior_run_best"), pick)
        for policy in ("underlimit_followup", "underlimit_plateau_enum")
        for block in [selection.get(policy) or {}]
        for pick in block.get("selected") or []
        if "parent_score" in pick
    ]
    if not reserved:
        return
    with (directory / "docking_results.csv").open(encoding="utf-8", newline="") as handle:
        results = {row["candidate_id"]: row for row in csv.DictReader(handle)}
    outcomes = []
    for policy, incumbent, pick in reserved:
        result = results.get(pick["candidate_id"], {})
        status = result.get("status", "missing")
        score = json.loads(result.get("measurement") or "{}").get("score") if status == "completed" else None
        outcomes.append({
            **pick, "policy": policy, "status": status, "dock_score": score,
            "prior_run_best": incumbent,
            "improvement_vs_parent": round(pick["parent_score"] - score, 6) if score is not None else None,
            "improvement_vs_run_best": round(incumbent - score, 6) if score is not None and incumbent is not None else None,
        })
    write_json(directory / "underlimit_reserve_outcomes.json", outcomes)


def _update_backtrack_archive(
    run_dir: Path,
    round_id: int,
    analysis: dict[str, Any],
    planner_settings: dict[str, Any] | None,
) -> None:
    """Persist in-run diverse docks; seed/merge with optional global archive."""
    settings = planner_settings or {}
    if not settings.get("backtrack_archive", True):
        return
    records = records_from_analysis_ranking(analysis)
    if not records:
        return
    endpoint = analysis.get("endpoint") or {}
    direction = endpoint.get("direction") or "minimize"
    score_threshold = float(settings.get("backtrack_score_threshold", -11.0))
    max_similarity = float(settings.get("backtrack_max_similarity", 0.55))
    max_per_scaffold = int(settings.get("backtrack_max_per_scaffold", 1))
    max_size = int(settings.get("backtrack_max_size", 32))
    metric = analysis.get("optimization_metric") or {}
    required_kind = metric.get("kind") if isinstance(metric, dict) else None
    required_weight = None
    if isinstance(metric, dict) and metric.get("weight") is not None:
        try:
            required_weight = float(metric["weight"])
        except (TypeError, ValueError):
            required_weight = None
    global_path = None
    if settings.get("global_backtrack", True):
        raw = settings.get("global_backtrack_path")
        if raw:
            global_path = Path(str(raw))
    if global_path is not None:
        from strategy_planner.backtrack_archive import (
            merge_run_archive_into_global,
            seed_run_archive_from_global,
        )

        seed_run_archive_from_global(
            run_dir,
            global_path,
            score_threshold=score_threshold,
            max_similarity=max_similarity,
            max_per_scaffold=max_per_scaffold,
            max_size=max_size,
            direction=direction,
            required_metric_kind=required_kind if isinstance(required_kind, str) else None,
            required_metric_weight=required_weight,
        )
    prev = load_backtrack_archive(run_dir / ARCHIVE_FILE)
    archive = update_backtrack_archive(
        prev,
        records,
        round_id=round_id,
        score_threshold=score_threshold,
        max_similarity=max_similarity,
        max_per_scaffold=max_per_scaffold,
        max_size=max_size,
        direction=direction,
    )
    write_backtrack_archive(run_dir / ARCHIVE_FILE, archive)
    write_backtrack_archive(
        run_dir / f"round_{round_id:03d}" / ARCHIVE_FILE,
        archive,
    )
    if global_path is not None:
        try:
            merge_run_archive_into_global(
                archive,
                global_path,
                score_threshold=score_threshold,
                max_similarity=max_similarity,
                max_per_scaffold=max_per_scaffold,
                max_size=int(
                    settings.get("global_backtrack_max_size", 64)
                ),
                direction=direction,
                round_id=round_id,
                required_metric_kind=required_kind if isinstance(required_kind, str) else None,
                required_metric_weight=required_weight,
            )
        except Exception:
            pass


def _fmt(value: Any, spec: str = "") -> str:
    if value is None:
        return "n/a"
    try:
        return format(value, spec) if spec else str(value)
    except (TypeError, ValueError):
        return str(value)


def collect_agent_traces(round_dir: Path) -> dict[str, Any]:
    """Planner plan + Designer worker summaries for one round."""
    plan = _load(round_dir / "round_spec.json") or {}
    generation = round_dir / "generation"
    usage = _load(generation / "usage.json") or {}

    workers: list[dict[str, Any]] = []
    for worker_dir in sorted(generation.glob("worker_*")):
        req = _load(worker_dir / "designer_request.json") or {}
        resp = _load(worker_dir / "designer_response.json") or {}
        seed = req.get("seed") or {}
        meta = resp.get("meta") or {}
        candidates = resp.get("candidates") or []
        workers.append({
            "worker_dir": worker_dir.name,
            "worker_id": seed.get("seed_id") or worker_dir.name,
            "mode": seed.get("mode") or resp.get("mode"),
            "parent_smiles": seed.get("smiles"),
            "instruction": (seed.get("instruction") or "")[:240],
            "keep_smarts": seed.get("keep_smarts") or [],
            "avoid_smarts": seed.get("avoid_smarts") or [],
            "requested": meta.get("requested"),
            "accepted": meta.get("accepted", len(candidates)),
            "attempts": meta.get("attempts"),
            "warnings": meta.get("warnings") or [],
            "candidate_notes": [c.get("note") for c in candidates[:5] if c.get("note")],
            "candidate_smiles": [c.get("smiles") for c in candidates[:5] if c.get("smiles")],
        })

    # Legacy single-seed layout fallback
    if not workers:
        for seed_dir in sorted(generation.glob("seed_*")):
            req = _load(seed_dir / "designer_request.json") or {}
            resp = _load(seed_dir / "designer_response.json") or {}
            seed = req.get("seed") or {}
            meta = resp.get("meta") or {}
            candidates = resp.get("candidates") or []
            workers.append({
                "worker_dir": seed_dir.name,
                "worker_id": seed.get("seed_id") or seed_dir.name,
                "mode": seed.get("mode") or resp.get("mode"),
                "parent_smiles": seed.get("smiles"),
                "instruction": (seed.get("instruction") or "")[:240],
                "keep_smarts": seed.get("keep_smarts") or [],
                "avoid_smarts": seed.get("avoid_smarts") or [],
                "requested": meta.get("requested"),
                "accepted": meta.get("accepted", len(candidates)),
                "attempts": meta.get("attempts"),
                "warnings": meta.get("warnings") or [],
                "candidate_notes": [c.get("note") for c in candidates[:5] if c.get("note")],
                "candidate_smiles": [c.get("smiles") for c in candidates[:5] if c.get("smiles")],
            })

    mix = ((plan.get("round_spec") or {}).get("mix")) if plan else None
    critic = _collect_critic_trace(round_dir)
    strategy = _load(round_dir / "strategy_decision.json") or (
        (plan.get("meta") or {}).get("strategy_decision")
    )
    return {
        "planner": {
            "round_id": plan.get("round_id"),
            "stop": plan.get("stop"),
            "stop_reason": plan.get("stop_reason"),
            "rationale_short": plan.get("rationale_short"),
            "mix": mix,
            "dock_k": (plan.get("round_spec") or {}).get("dock_k"),
            "n_propose": (plan.get("round_spec") or {}).get("n_propose"),
            "meta": plan.get("meta") or {},
            "workers": [
                {
                    "worker_id": w.get("worker_id"),
                    "mode": w.get("mode"),
                    "seed_id": w.get("seed_id"),
                    "smiles": w.get("smiles"),
                    "instruction": (w.get("instruction") or "")[:200],
                    "n_propose": w.get("n_propose"),
                }
                for w in (plan.get("workers") or [])
            ],
        },
        "strategy": strategy,
        "designers": workers,
        "critic": critic,
        "generation_usage": usage,
    }


def _collect_critic_trace(round_dir: Path) -> dict[str, Any] | None:
    """Summarize Critic / Evaluator artifacts for terminal display."""
    latest = _load(round_dir / "critic_investigation_latest.json")
    if not latest:
        report = _load(round_dir / "critic_report.json")
        if not report:
            return None
        return {
            "mode": "single_request",
            "status": report.get("status"),
            "fallback": "scorecard_only" if report.get("status") != "completed" else None,
            "findings": [],
            "next_steps": [],
            "calls": [],
        }

    investigation = None
    export = latest.get("export")
    if export:
        investigation = _load(Path(export))
    if investigation is None:
        iid = latest.get("investigation_id")
        if iid:
            investigation = _load(round_dir / "investigations" / iid / "investigation.json")

    final = (investigation or {}).get("final_report") or {}
    calls_raw = (investigation or {}).get("calls") or []
    call_rows = []
    for c in calls_raw:
        req = (c.get("request") or {}).get("request") or {}
        attempt = (c.get("request") or {}).get("attempt") or {}
        call_rows.append({
            "step": c.get("step_number"),
            "role": c.get("role"),
            "phase": c.get("phase"),
            "status": c.get("status"),
            "model": req.get("model"),
            "attempt": attempt.get("attempt"),
            "max_attempts": attempt.get("max_attempts"),
            "enable_thinking": attempt.get("enable_thinking"),
            "reasoning_effort": attempt.get("reasoning_effort"),
            "error_type": c.get("error_type"),
            "tokens": c.get("total_tokens"),
        })

    status = latest.get("status")
    audit_status = latest.get("audit_status")
    verdict = latest.get("evaluator_assessment")
    # Planner only consumes audited-acceptable notes; otherwise continue from scores.
    handoff_ok = status == "completed" and audit_status == "completed" and verdict == "acceptable"
    fallback = None if handoff_ok else "scorecard_only"

    findings = []
    for f in (final.get("findings") or [])[:5]:
        findings.append({
            "category": f.get("category"),
            "text": (f.get("text") or "")[:160],
        })
    next_steps = []
    for s in (final.get("next_steps") or [])[:4]:
        next_steps.append({
            "action": s.get("action") or s.get("category"),
            "text": (s.get("text") or s.get("rationale") or "")[:120],
        })

    checks = latest.get("checks") or (investigation or {}).get("checks") or {}
    return {
        "mode": "investigation",
        "investigation_id": latest.get("investigation_id"),
        "status": status,
        "stop_reason": latest.get("stop_reason") or (investigation or {}).get("stop_reason"),
        "audit_status": audit_status,
        "evaluator_assessment": verdict,
        "execution_status": checks.get("execution_status") if isinstance(checks, dict) else None,
        "fallback": fallback,
        "calls": call_rows,
        "findings": findings,
        "next_steps": next_steps,
        "export": latest.get("export"),
    }


def extract_round_metrics(
    analysis: dict[str, Any] | None,
    summary: dict[str, Any],
    *,
    evaluation: dict[str, Any] | None = None,
    qed_pen: bool = False,
) -> dict[str, Any]:
    """Compact potency / diversity / novelty / improvement slice."""
    counts = summary.get("counts") or {}
    best_round = summary.get("best_docked_this_round") or {}
    best_run = summary.get("best_docked_in_run") or {}
    metrics: dict[str, Any] = {
        "status": summary.get("status"),
        "proposed": counts.get("proposed"),
        "predicted": counts.get("predicted"),
        "docked_ok": counts.get("docking_succeeded"),
        "best_dock_this_round": (best_round.get("measurement") or {}).get("score"),
        "best_dock_in_run": (best_run.get("measurement") or {}).get("score"),
        "budget": summary.get("budget"),
        "generation_usage": summary.get("generation_usage"),
        "score_display": "f2_qed_pen" if qed_pen else "docking",
    }
    if qed_pen and evaluation:
        from workflow_controller.qed_pen import best_objective_row

        best_obj = best_objective_row(list(evaluation.get("molecules") or []))
        if best_obj is not None:
            metrics["best_objective_this_round"] = best_obj["objective_score"]
            metrics["best_objective_candidate_id"] = best_obj["candidate_id"]
            metrics["best_objective_docking"] = best_obj["docking_score"]
            metrics["best_objective_qed"] = best_obj["qed"]
    if not analysis:
        metrics["analysis"] = None
        return metrics

    improvement = analysis.get("improvement") or {}
    diversity = (analysis.get("diversity") or {}).get("docked_this_round") or {}
    novelty = (analysis.get("novelty") or {}).get("docked_this_round") or {}
    success = analysis.get("success") or {}
    elites = analysis.get("elites") or {}
    best = improvement.get("best_this_round")
    potency_best = best.get("score") if isinstance(best, dict) else best
    potency_id = best.get("candidate_id") if isinstance(best, dict) else None
    if qed_pen and metrics.get("best_objective_this_round") is not None:
        potency_best = metrics["best_objective_this_round"]
        potency_id = metrics.get("best_objective_candidate_id")
    metrics.update({
        "analysis": True,
        "potency": {
            "best_this_round": potency_best,
            "best_candidate_id": potency_id,
            "best_dock_this_round": (
                best.get("score") if isinstance(best, dict) else best
            ),
            "improved_vs_prior_best": improvement.get("improved"),
            "delta_vs_best": improvement.get("delta_vs_best"),
            "delta_vs_seed_baseline": improvement.get("delta_vs_seed_baseline"),
            "rounds_since_improvement": improvement.get("rounds_since_improvement"),
            "last_improvement_round": improvement.get("last_improvement_round"),
            "success_rate_of_docked": success.get("success_rate_of_docked"),
            "n_success": success.get("n_success"),
        },
        "diversity": {
            "n_scaffolds": diversity.get("n_scaffolds"),
            "internal_diversity": diversity.get("internal_diversity"),
            "mean_nearest_neighbor_similarity": diversity.get("mean_nearest_neighbor_similarity"),
            "scaffold_entropy": diversity.get("scaffold_entropy"),
        },
        "novelty": {
            "available": novelty.get("available"),
            "fraction_novel_exact": novelty.get("fraction_novel_exact"),
            "mean_novelty": novelty.get("mean_novelty"),
            "min_novelty": novelty.get("min_novelty"),
            "fraction_novel_below_similarity": novelty.get("fraction_novel_below_similarity"),
        },
        "elites": {
            "size": elites.get("size"),
            "max_size": elites.get("max_size"),
            "n_promoted": len(elites.get("promoted") or []),
            "n_demoted": len(elites.get("demoted") or []),
            "cross_mode_promotions": elites.get("cross_mode_promotions"),
        },
    })
    return metrics


def print_round_report(
    console: Console,
    *,
    round_id: int,
    run_id: str,
    metrics: dict[str, Any],
    traces: dict[str, Any],
) -> None:
    console.print()
    console.rule(f"[bold]Round {round_id} · {run_id}")

    # Metrics table
    table = Table(title="Evaluation metrics", show_header=True, header_style="bold")
    table.add_column("Axis")
    table.add_column("Metric")
    table.add_column("Value", justify="right")

    pot = metrics.get("potency") or {}
    div = metrics.get("diversity") or {}
    nov = metrics.get("novelty") or {}
    elites = metrics.get("elites") or {}
    qed_pen = metrics.get("score_display") == "f2_qed_pen"
    primary_label = "best f=F2+10(1-QED) this round" if qed_pen else "best dock this round"
    primary_run_label = "best f=F2+10(1-QED) in run" if qed_pen else "best dock in run"
    primary_value = (
        metrics.get("best_objective_this_round")
        if qed_pen and metrics.get("best_objective_this_round") is not None
        else pot.get("best_this_round")
    )
    primary_run = (
        metrics.get("best_objective_in_run")
        if qed_pen and metrics.get("best_objective_in_run") is not None
        else metrics.get("best_dock_in_run")
    )

    rows = [
        ("Status", "round status", metrics.get("status")),
        ("Funnel", "proposed / predicted / docked",
         f"{_fmt(metrics.get('proposed'))} / {_fmt(metrics.get('predicted'))} / {_fmt(metrics.get('docked_ok'))}"),
        ("Potency", primary_label, _fmt(primary_value, ".3f")),
        ("Potency", primary_run_label, _fmt(primary_run, ".3f")),
    ]
    if qed_pen:
        rows.extend([
            ("Potency", "best dock this round (raw)", _fmt(
                pot.get("best_dock_this_round") or metrics.get("best_dock_this_round"), ".3f"
            )),
            ("Potency", "QED at best f", _fmt(metrics.get("best_objective_qed"), ".3f")),
        ])
    rows.extend([
        ("Potency", "improved vs prior best", pot.get("improved_vs_prior_best")),
        ("Potency", "delta vs prior best", _fmt(pot.get("delta_vs_best"), "+.3f")),
        ("Potency", "delta vs seed baseline", _fmt(pot.get("delta_vs_seed_baseline"), "+.3f")),
        ("Potency", "rounds since improvement", pot.get("rounds_since_improvement")),
        ("Potency", "success rate (docked)", _fmt(pot.get("success_rate_of_docked"), ".1%")),
        ("Diversity", "n scaffolds (docked)", div.get("n_scaffolds")),
        ("Diversity", "internal diversity", _fmt(div.get("internal_diversity"), ".3f")),
        ("Diversity", "mean NN similarity", _fmt(div.get("mean_nearest_neighbor_similarity"), ".3f")),
        ("Diversity", "scaffold entropy", _fmt(div.get("scaffold_entropy"), ".3f")),
        ("Novelty", "exact novel fraction", _fmt(nov.get("fraction_novel_exact"), ".1%")),
        ("Novelty", "mean novelty (1−Tanimoto)", _fmt(nov.get("mean_novelty"), ".3f")),
        ("Novelty", "min novelty", _fmt(nov.get("min_novelty"), ".3f")),
        ("Elites", "size / promoted / demoted",
         f"{_fmt(elites.get('size'))}/{_fmt(elites.get('max_size'))} · "
         f"+{_fmt(elites.get('n_promoted'))} / -{_fmt(elites.get('n_demoted'))}"),
    ])
    for axis, name, value in rows:
        table.add_row(axis, name, str(value))
    console.print(table)

    # Planner trace
    planner = traces.get("planner") or {}
    mix = planner.get("mix") or {}
    plan_lines = [
        f"rationale: {planner.get('rationale_short') or 'n/a'}",
        f"mix: local={mix.get('local', 'n/a')} diverse={mix.get('diverse', 'n/a')} "
        f"explore={mix.get('explore', 'n/a')} · dock_k={planner.get('dock_k')} · "
        f"n_propose={planner.get('n_propose')}",
        f"meta: {json.dumps(planner.get('meta') or {}, sort_keys=True)}",
    ]
    if planner.get("stop"):
        plan_lines.append(f"STOP: {planner.get('stop_reason')}")
    for w in planner.get("workers") or []:
        plan_lines.append(
            f"  [{w.get('mode')}] {w.get('worker_id')} seed={w.get('seed_id')} "
            f"n={w.get('n_propose')} · {(w.get('instruction') or '')[:100]}"
        )
    console.print(Panel("\n".join(plan_lines), title="Planner trace", border_style="cyan"))

    # Strategy (search control)
    strategy = traces.get("strategy") or {}
    if strategy:
        strat_lines: list[str] = []
        focus = strategy.get("focus_lineage_ids") or []
        focus_s = ", ".join(str(f)[:36] for f in focus[:3]) or "—"
        strat_lines.append(
            f"stance: {strategy.get('stance') or 'n/a'} · "
            f"source: {strategy.get('source') or 'n/a'}"
        )
        strat_lines.append(f"focus: [{focus_s}]")
        if strategy.get("rationale"):
            strat_lines.append(f"rationale: {(strategy.get('rationale') or '')[:200]}")
        knobs = strategy.get("knob_deltas") or {}
        if knobs:
            strat_lines.append(
                f"knobs: {json.dumps(knobs, sort_keys=True)}"
            )
        console.print(
            Panel("\n".join(strat_lines), title="Strategy", border_style="green")
        )
    else:
        console.print("[dim]Strategy: not recorded this round[/dim]")

    # Critic / Evaluator traces
    critic = traces.get("critic")
    if critic:
        call_bits = []
        for c in critic.get("calls") or []:
            attempt = c.get("attempt")
            attempt_s = f" attempt={attempt}/{c.get('max_attempts')}" if attempt else ""
            think = ""
            if c.get("enable_thinking") is not None:
                think = f" think={c.get('enable_thinking')}/{c.get('reasoning_effort')}"
            call_bits.append(
                f"  [{c.get('role')}/{c.get('phase')}] step={c.get('step')} "
                f"model={c.get('model')} status={c.get('status')}{attempt_s}{think}"
                + (f" err={c.get('error_type')}" if c.get("error_type") else "")
            )
        critic_lines = [
            f"status: {critic.get('status')} · audit: {critic.get('audit_status')} · "
            f"verdict: {critic.get('evaluator_assessment')}",
            f"stop: {critic.get('stop_reason') or 'n/a'} · "
            f"execution: {critic.get('execution_status') or 'n/a'} · "
            f"fallback: {critic.get('fallback') or 'none'}",
        ]
        if critic.get("investigation_id"):
            critic_lines.append(f"investigation: {critic.get('investigation_id')}")
        critic_lines.extend(call_bits or ["  (no agent calls recorded)"])
        for f in critic.get("findings") or []:
            critic_lines.append(f"  finding[{f.get('category')}]: {f.get('text')}")
        for s in critic.get("next_steps") or []:
            critic_lines.append(f"  next[{s.get('action')}]: {s.get('text')}")
        console.print(Panel("\n".join(critic_lines), title="Critic / Evaluator trace", border_style="magenta"))
    else:
        console.print("[dim]Critic: not run this round[/dim]")

    # Designer traces
    designer_table = Table(title="Designer worker traces", show_header=True, header_style="bold")
    designer_table.add_column("Worker", style="bold")
    designer_table.add_column("Mode")
    designer_table.add_column("Accepted", justify="right")
    designer_table.add_column("Instruction")
    designer_table.add_column("Notes / warnings")
    for w in traces.get("designers") or []:
        notes = "; ".join((w.get("candidate_notes") or [])[:2]) or "—"
        warns = "; ".join((w.get("warnings") or [])[:2])
        extra = notes if not warns else f"{notes} | WARN: {warns}"
        designer_table.add_row(
            str(w.get("worker_id")),
            str(w.get("mode")),
            f"{w.get('accepted')}/{w.get('requested')}",
            (w.get("instruction") or "")[:80],
            extra,
        )
    console.print(designer_table)

    usage = traces.get("generation_usage") or metrics.get("generation_usage") or {}
    tokens = usage.get("tokens") or {}
    console.print(
        f"[dim]Generation usage: api_calls={usage.get('api_calls')} · "
        f"total_tokens={tokens.get('total_tokens') if isinstance(tokens, dict) else tokens} · "
        f"budget={metrics.get('budget')}[/dim]"
    )


def print_run_timeline(console: Console, history: list[dict[str, Any]]) -> None:
    qed_pen = any((row.get("metrics") or {}).get("score_display") == "f2_qed_pen" for row in history)
    table = Table(title="Multi-round timeline", show_header=True, header_style="bold magenta")
    table.add_column("Round", justify="right")
    table.add_column("Best f" if qed_pen else "Best dock", justify="right")
    table.add_column("Δ vs prior", justify="right")
    table.add_column("Improved?")
    table.add_column("Scaffolds", justify="right")
    table.add_column("Novel%", justify="right")
    table.add_column("Mix L/D/E")
    table.add_column("Critic")
    table.add_column("Since↑", justify="right")
    for row in history:
        m = row["metrics"]
        pot = m.get("potency") or {}
        div = m.get("diversity") or {}
        nov = m.get("novelty") or {}
        traces = row.get("traces") or {}
        mix = (traces.get("planner") or {}).get("mix") or {}
        mix_s = f"{mix.get('local', '-')}/{mix.get('diverse', '-')}/{mix.get('explore', '-')}"
        critic = traces.get("critic") or {}
        verdict = critic.get("evaluator_assessment") or critic.get("status") or "—"
        best = (
            m.get("best_objective_this_round")
            if m.get("score_display") == "f2_qed_pen" and m.get("best_objective_this_round") is not None
            else (pot.get("best_this_round") or m.get("best_dock_this_round"))
        )
        table.add_row(
            str(row["round_id"]),
            _fmt(best, ".3f"),
            _fmt(pot.get("delta_vs_best"), "+.3f"),
            str(pot.get("improved_vs_prior_best")),
            _fmt(div.get("n_scaffolds")),
            _fmt(nov.get("fraction_novel_exact"), ".0%"),
            mix_s,
            str(verdict),
            _fmt(pot.get("rounds_since_improvement")),
        )
    console.print()
    console.print(table)


def run_multi_round(
    *,
    config_path: Path,
    rounds: int,
    env_file: Path | None,
    run_id: str | None,
    start_round: int,
    verbose: bool,
    seeds_file: Path | None = None,
    interrupt_rsi: int | None = None,
    underlimit_followup: bool = False,
    designer_nomination_pair: bool = False,
    nomination_parent_cutoff: float | None = None,
    round_seed: int | None = None,
) -> int:
    console = Console()
    config, components, root = load_config(config_path, env_file)
    analysis_kwargs = load_analysis(config_path, config, components)
    if analysis_kwargs is None:
        console.print(
            "[yellow]Warning: config has no analysis block; "
            "diversity/novelty/elite metrics and planner feedback for later rounds will be limited.[/yellow]"
        )

    if seeds_file is not None:
        seeds = load_seeds_file(seeds_file, target=config.target)
        if not 1 <= len(seeds) <= config.max_proposals:
            raise ValueError(
                f"--seeds-file must provide 1..{config.max_proposals} seeds "
                f"(got {len(seeds)})"
            )
        config = replace(config, seeds=seeds)

    if run_id:
        config = replace(config, run_id=run_id, round_id=start_round)
        fresh_first = False
    else:
        config = _fresh_run(config, root)
        fresh_first = True
        start_round = 1

    run_dir = root / config.run_id
    supervision_path = run_dir / "campaign_supervision.json"
    supervision = _load(supervision_path) or {}
    if round_seed is not None:
        if not fresh_first:
            raise ValueError("--round-seed applies to fresh runs; resumes use the saved seed")
        supervision["round_seed"] = round_seed
    if "round_seed" in supervision:
        config = replace(config, seed=supervision["round_seed"])
    stop_at_objective = supervision.get("stop_at_objective") if config.target.upper() == "F2" else None
    history: list[dict[str, Any]] = []
    exit_code = 0
    seed_lines = "\n".join(f"  {i}. {s}" for i, s in enumerate(config.seeds, start=1))
    planner_settings = getattr(components.generator, "planner_settings", None) or {}
    from workflow_controller.qed_pen import is_qed_pen_display

    metric = getattr(components, "optimization_metric", None)
    qed_pen_display = (
        getattr(metric, "kind", None) == "f2_qed_pen"
        or is_qed_pen_display(settings=planner_settings)
    )
    if underlimit_followup:
        if config.target.upper() != "F2" or qed_pen_display or analysis_kwargs is None:
            raise ValueError("--underlimit-followup requires raw F2 docking with round analysis")
        supervision["underlimit_followup"] = True
    if designer_nomination_pair:
        if config.target.upper() != "F2" or qed_pen_display or analysis_kwargs is None:
            raise ValueError("--designer-nomination-pair requires raw F2 docking with round analysis")
        supervision["designer_nomination_pair"] = True
    if nomination_parent_cutoff is not None:
        if not supervision.get("designer_nomination_pair"):
            raise ValueError("--nomination-parent-cutoff requires --designer-nomination-pair")
        if not math.isfinite(nomination_parent_cutoff) or len(config.seeds) + 2 > config.docking_budget:
            raise ValueError("The anchored nomination experiment needs a finite cutoff and room for the seeds and pair")
        supervision["nomination_parent_cutoff"] = nomination_parent_cutoff
    if supervision.get("designer_nomination_pair"):
        if supervision.get("underlimit_followup"):
            raise ValueError("Use the nomination comparison without --underlimit-followup")
        components.generator.nominate_local_candidate = True
    if underlimit_followup or designer_nomination_pair or nomination_parent_cutoff is not None or round_seed is not None:
        write_json(supervision_path, supervision)
    best_objective_in_run: float | None = None
    if qed_pen_display and start_round > 1:
        for prior in range(1, start_round):
            metrics = _load(run_dir / f"round_{prior:03d}" / "round_metrics.json")
            value = (metrics or {}).get("best_objective_this_round")
            if value is not None and (best_objective_in_run is None or value < best_objective_in_run):
                best_objective_in_run = float(value)

    interrupt_note = (
        f"\ninterrupt_rsi={interrupt_rsi}" if interrupt_rsi and interrupt_rsi > 0 else ""
    )
    console.print(Panel(
        f"run_id=[bold]{config.run_id}[/bold]\n"
        f"rounds={start_round}..{start_round + rounds - 1}\n"
        f"output={run_dir}\n"
        f"max_proposals={config.max_proposals} · docking_budget={config.docking_budget} · "
        f"batch={config.docking_batch_size}{interrupt_note}\n"
        f"starter seeds ({len(config.seeds)}):\n{seed_lines}",
        title="Multi-round live run",
        border_style="green",
    ))
    interrupt_info: dict[str, Any] | None = None

    with terminal_stream() as stream:
        for offset in range(rounds):
            rid = start_round + offset
            round_config = replace(config, round_id=rid)
            # Only the very first call of a brand-new experiment uses fresh=_fresh_run result;
            # subsequent rounds reuse the same run_id.
            if offset == 0 and fresh_first:
                # config already has unique run_id and round_id=1
                round_config = config
            directory = run_dir / f"round_{rid:03d}"
            output = TerminalOutput(stream, verbose=verbose, json_output=False)
            try:
                output.setup()
                if analysis_kwargs is not None:
                    output.enable_analysis()
                if components.evaluation is not None:
                    output.enable_evaluation(critic=components.evaluation.critic is not None)
                summary = run_round(round_config, components, root, progress=output)
                report = None
                if analysis_kwargs is not None:
                    output.event(
                        "Analysis: building reports from saved results...",
                        kind="analysis",
                        state="running",
                        detail="building reports",
                    )
                    started = time.monotonic()
                    try:
                        report = write_round_analysis(run_dir, rid, **analysis_kwargs)
                        planner_settings = getattr(
                            components.generator, "planner_settings", None
                        )
                        pose_settings = (
                            (planner_settings or {}).get("pose_reports")
                            if isinstance(planner_settings, dict)
                            else None
                        )
                        if isinstance(pose_settings, dict) and pose_settings.get(
                            "enabled"
                        ):
                            try:
                                from docking_selection.pose_report import (
                                    backfill_run_pose_reports,
                                )

                                stats = backfill_run_pose_reports(run_dir)
                                if stats.get("written"):
                                    console.print(
                                        f"[dim]Pose reports: wrote {stats['written']} "
                                        f"(scanned {stats['scanned']})[/dim]"
                                    )
                            except Exception as pose_exc:
                                console.print(
                                    f"[yellow]Pose report backfill skipped "
                                    f"({type(pose_exc).__name__})[/yellow]"
                                )
                        try:
                            _update_backtrack_archive(
                                run_dir, rid, report, planner_settings
                            )
                        except Exception as archive_exc:
                            console.print(
                                f"[yellow]Backtrack archive update skipped "
                                f"({type(archive_exc).__name__})[/yellow]"
                            )
                        try:
                            from experiment_memory.lineage_summary import (
                                lineage_summary as _lineage_summary,
                            )
                            from workflow_controller.state import ExperimentStore

                            store = ExperimentStore(run_dir / "state.sqlite")
                            try:
                                obj_kind = None
                                qed_w = 10.0
                                try:
                                    display = str(
                                        (planner_settings or {}).get(
                                            "display_score"
                                        )
                                        or ""
                                    ).strip().lower()
                                    if display in {"f2_qed_pen", "qed_pen"}:
                                        obj_kind = "f2_qed_pen"
                                    qed_w = float(
                                        (planner_settings or {}).get(
                                            "qed_pen_weight", 10.0
                                        )
                                    )
                                except (TypeError, ValueError):
                                    qed_w = 10.0
                                lineage = _lineage_summary(
                                    store,
                                    before_round=rid + 1,
                                    objective_kind=obj_kind,
                                    qed_weight=qed_w,
                                )
                            finally:
                                store.close()
                            write_json(
                                directory / "lineage_summary.json", lineage
                            )
                        except Exception as lineage_exc:
                            console.print(
                                f"[yellow]Lineage summary skipped "
                                f"({type(lineage_exc).__name__})[/yellow]"
                            )
                        try:
                            from experiment_memory.edit_trends import (
                                update_edit_trends_for_round,
                            )

                            update_edit_trends_for_round(
                                run_dir, report, round_id=rid
                            )
                        except Exception as trends_exc:
                            console.print(
                                f"[yellow]Edit trends skipped "
                                f"({type(trends_exc).__name__})[/yellow]"
                            )
                        try:
                            from experiment_memory.allocation_journal import (
                                close_open_allocations,
                            )

                            run_best_f = None
                            improvement = (report or {}).get("improvement") or {}
                            known = improvement.get("best_known_f") or improvement.get(
                                "best_so_far"
                            )
                            if isinstance(known, dict) and known.get("score") is not None:
                                run_best_f = float(known["score"])
                            close_open_allocations(
                                run_dir,
                                closed_round=rid,
                                candidates_csv=directory / "candidates.csv",
                                run_best_f=run_best_f,
                                metric=metric,
                            )
                        except Exception as alloc_exc:
                            console.print(
                                f"[yellow]Allocation journal close skipped "
                                f"({type(alloc_exc).__name__})[/yellow]"
                            )
                        elapsed = time.monotonic() - started
                        output.event(
                            f"Analysis: finished in {elapsed:.1f}s.",
                            kind="analysis",
                            state="done",
                            detail="3 reports saved",
                            seconds=elapsed,
                        )
                    except Exception as exc:
                        elapsed = time.monotonic() - started
                        output.event(
                            f"Analysis: failed ({type(exc).__name__}).",
                            kind="analysis",
                            state="failed",
                            detail=type(exc).__name__,
                            seconds=elapsed,
                        )
                        console.print(f"[red]Analysis failed ({type(exc).__name__}: {exc})[/red]")
                        exit_code = 1
                output.finish(
                    summary,
                    directory,
                    analysis=report,
                    analysis_failed=report is None and analysis_kwargs is not None,
                    qed_pen=qed_pen_display,
                )
            except KeyboardInterrupt:
                output.stop()
                console.print("[yellow]Interrupted.[/yellow]")
                return 130
            except Exception as exc:
                output.stop()
                console.print(f"[red]{type(exc).__name__}: {exc}[/red]")
                return 1
            finally:
                output.stop()

            traces = collect_agent_traces(directory)
            analysis = _load(directory / "docking_analysis.json")
            evaluation = _load(directory / "multi_metric_evaluation.json")
            metrics = extract_round_metrics(
                analysis,
                summary,
                evaluation=evaluation,
                qed_pen=qed_pen_display,
            )
            if qed_pen_display and metrics.get("best_objective_this_round") is not None:
                cur = float(metrics["best_objective_this_round"])
                if best_objective_in_run is None or cur < best_objective_in_run:
                    best_objective_in_run = cur
            if qed_pen_display and best_objective_in_run is not None:
                metrics["best_objective_in_run"] = best_objective_in_run
            write_json(directory / "agent_traces.json", traces)
            write_json(directory / "round_metrics.json", metrics)
            if supervision.get("underlimit_followup") and analysis is not None:
                _write_underlimit_reserve_outcomes(directory, analysis)
            if supervision.get("designer_nomination_pair"):
                pair = ((analysis or {}).get("selection") or {}).get("designer_nomination_pair")
                if pair:
                    with (directory / "docking_results.csv").open(encoding="utf-8", newline="") as handle:
                        results = {row["candidate_id"]: row for row in csv.DictReader(handle)}
                    for arm in ("designer", "chemprop"):
                        pick = pair[arm]
                        result = results.get(pick["candidate_id"], {})
                        pick["status"] = result.get("status", "missing")
                        pick["dock_score"] = json.loads(result.get("measurement") or "{}").get("score")
                        pick["improved_parent"] = (
                            pick["dock_score"] < pair["parent_score"] if pick["dock_score"] is not None else None
                        )
                    scores = [pair[arm]["dock_score"] for arm in ("designer", "chemprop")]
                    pair["winner"] = (
                        ("designer" if scores[0] < scores[1] else "chemprop" if scores[1] < scores[0] else "tie")
                        if None not in scores else None
                    )
                    write_json(directory / "designer_nomination_pair.json", pair)
                    console.print(f"Designer nomination comparison: {pair['winner'] or 'incomplete'} {scores}")

            print_round_report(
                console,
                round_id=rid,
                run_id=round_config.run_id,
                metrics=metrics,
                traces=traces,
            )
            critic_trace = traces.get("critic") or {}
            history.append({"round_id": rid, "metrics": metrics, "traces": {
                "planner": traces.get("planner"),
                "strategy": traces.get("strategy"),
                "designer_count": len(traces.get("designers") or []),
                "critic": {
                    "status": critic_trace.get("status"),
                    "evaluator_assessment": critic_trace.get("evaluator_assessment"),
                    "fallback": critic_trace.get("fallback"),
                    "findings": critic_trace.get("findings") or [],
                    "next_steps": critic_trace.get("next_steps") or [],
                } if traces.get("critic") else None,
                "generation_usage": traces.get("generation_usage"),
            }})

            if analysis_kwargs is not None and report is None:
                break

            if stop_at_objective is not None:
                from workflow_controller.f2_target import verify_f2_target

                hit = verify_f2_target(
                    run_dir, rid, stop_at_objective, qed_pen=qed_pen_display,
                    qed_weight=float(getattr(metric, "weight", 10.0)),
                )
                if hit:
                    write_json(run_dir / "target_hit.json", hit)
                    console.print(f"[green]Verified target at round {rid}: {hit['objective']:.6f}[/green]")
                    break

            if summary.get("status") not in {"completed", "completed_with_errors", "no_candidates", "budget_exhausted"}:
                exit_code = 2
            if summary.get("status") == "budget_exhausted":
                console.print("[yellow]Docking budget exhausted; stopping early.[/yellow]")
                break
            if (traces.get("planner") or {}).get("stop"):
                console.print(
                    f"[yellow]Planner requested stop: "
                    f"{(traces.get('planner') or {}).get('stop_reason')}[/yellow]"
                )
                break

            if interrupt_rsi is not None and interrupt_rsi > 0:
                rsi = (metrics.get("potency") or {}).get("rounds_since_improvement")
                try:
                    rsi_n = int(rsi) if rsi is not None else None
                except (TypeError, ValueError):
                    rsi_n = None
                if rsi_n is not None and rsi_n >= interrupt_rsi:
                    interrupt_info = {
                        "reason": "rsi",
                        "rsi": rsi_n,
                        "threshold": interrupt_rsi,
                        "round_id": rid,
                        "run_id": config.run_id,
                        "next_round_id": rid + 1,
                    }
                    write_json(run_dir / "meta_interrupt.json", interrupt_info)
                    console.print(
                        f"[yellow]RSI interrupt: rounds_since_improvement={rsi_n} "
                        f">= {interrupt_rsi} at round {rid}; pausing for meta.[/yellow]"
                    )
                    break

    print_run_timeline(console, history)
    from meta_harness.score import campaign_score_from_run

    campaign_score = campaign_score_from_run(run_dir)
    report_path = run_dir / "multi_round_report.json"
    # When continuing a run, merge with prior history if present.
    prior_report = _load(report_path) or {}
    prior_history = prior_report.get("history") if isinstance(prior_report, dict) else None
    if run_id and isinstance(prior_history, list) and prior_history:
        seen = {row.get("round_id") for row in history}
        merged = [row for row in prior_history if row.get("round_id") not in seen]
        merged.extend(history)
        merged.sort(key=lambda row: int(row.get("round_id") or 0))
        history = merged
    write_json(report_path, {
        "run_id": config.run_id,
        "config": str(config_path),
        "rounds_requested": rounds,
        "rounds_completed": len(history),
        "history": history,
        "campaign_score": campaign_score,
        "interrupt": interrupt_info,
    })
    write_json(run_dir / "campaign_score.json", campaign_score)
    if interrupt_info is None and (run_dir / "meta_interrupt.json").is_file():
        # Clear stale interrupt marker after a clean completion/resume segment.
        try:
            (run_dir / "meta_interrupt.json").unlink()
        except OSError:
            pass
    console.print(f"\n[green]Wrote[/green] {report_path}")
    console.print(
        f"[dim]campaign top5pct_mean={campaign_score.get('top5pct_mean')} "
        f"best={campaign_score.get('best_dock')} n_docked={campaign_score.get('n_docked')}[/dim]"
    )
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run N workflow rounds on one run_id; print potency/diversity/novelty + agent traces."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=_ROOT / "configs" / "team-30-rounds.example.json",
        help="Team config with planner + analysis (default: configs/team-30-rounds.example.json)",
    )
    parser.add_argument("--rounds", type=int, default=5, help="Number of rounds to run (default: 5)")
    parser.add_argument("--env-file", type=Path, help="Optional dotenv with NRP_LLM_API_KEY")
    parser.add_argument("--run-id", help="Continue an existing run instead of starting a fresh one")
    parser.add_argument(
        "--start-round",
        type=int,
        default=1,
        help="First round id when continuing with --run-id (default: 1)",
    )
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--round-seed", type=int, help="Set the search seed for a fresh run")
    parser.add_argument(
        "--seeds-file",
        type=Path,
        help=(
            "Override starter SMILES: JSON {\"seeds\": [...]}, a list, "
            "docking_selection seeds portfolio (roles.elite/diverse), "
            "or one SMILES per line. Default: round.seeds / round.seeds_file in config."
        ),
    )
    parser.add_argument(
        "--interrupt-rsi",
        type=int,
        default=None,
        help="Stop early when rounds_since_improvement >= N (writes meta_interrupt.json)",
    )
    parser.add_argument(
        "--underlimit-followup",
        action="store_true",
        help="Reserve Underlimit follow-up docks after gains and run recurring enum blocks from RSI 5",
    )
    parser.add_argument("--designer-nomination-pair", action="store_true",
                        help="Reserve two slots for a designer nominee and its ChemProp-ranked sibling")
    parser.add_argument("--nomination-parent-cutoff", type=float,
                        help="Re-dock the starting parents and compare siblings only below or at this parent score")
    args = parser.parse_args(argv)
    if args.rounds < 1:
        parser.error("--rounds must be >= 1")
    if args.run_id is None and args.start_round != 1:
        parser.error("--start-round without --run-id is only valid when continuing a run")
    if args.round_seed is not None and (args.run_id is not None or not 0 <= args.round_seed <= 2147483647):
        parser.error("--round-seed requires a fresh run and a seed from 0 to 2147483647")
    if args.interrupt_rsi is not None and args.interrupt_rsi < 1:
        parser.error("--interrupt-rsi must be >= 1")
    return run_multi_round(
        config_path=args.config.resolve(),
        rounds=args.rounds,
        env_file=args.env_file,
        run_id=args.run_id,
        start_round=args.start_round,
        verbose=args.verbose,
        seeds_file=args.seeds_file.resolve() if args.seeds_file else None,
        interrupt_rsi=args.interrupt_rsi,
        underlimit_followup=args.underlimit_followup,
        designer_nomination_pair=args.designer_nomination_pair,
        nomination_parent_cutoff=args.nomination_parent_cutoff,
        round_seed=args.round_seed,
    )


if __name__ == "__main__":
    raise SystemExit(main())
