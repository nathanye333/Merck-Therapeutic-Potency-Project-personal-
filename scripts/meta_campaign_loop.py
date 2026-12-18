#!/usr/bin/env python3
"""Campaign meta-harness: run N rounds → LLM config patch → re-run → keep/revert.

Example:
  python scripts/meta_campaign_loop.py \\
    --config configs/team-planner-critic-le155-focus153.json \\
    --rounds 40 --trials 4 --env-file .env

  # QED-pen campaign (no critic; meta scores f = F2+10*(1-QED)):
  python scripts/meta_campaign_loop.py \\
    --config configs/team-planner-critic-f2-qed-pen.json \\
    --rounds 40 --trials 4 --env-file .env

  # Skip seed/archive preflight (fixed-seed A/B):
  python scripts/meta_campaign_loop.py --config ... --no-refresh-seeds --no-harvest-archive

  # Score an existing run and write patch/suggestions without launching another campaign:
  python scripts/meta_campaign_loop.py \\
    --config configs/team-planner-critic-le155-focus153.json \\
    --from-run runs/team_f2_le155_focus153_805d9152ebb9 \\
    --propose-only --env-file .env

  # Resume after a crashed RSI restart: apply the saved proposal (with repair) and launch:
  python scripts/meta_campaign_loop.py \\
    --config configs/team-planner-critic-le155-focus153.json \\
    --from-proposal meta/team_f2_le155_focus153/proposal_interrupt_champion_883d433e.json \\
    --env-file .env
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from rich.console import Console  # noqa: E402
from rich.panel import Panel  # noqa: E402
from rich.table import Table  # noqa: E402

from meta_harness.context import build_campaign_diagnosis  # noqa: E402
from meta_harness.offline_wave import run_offline_wave, validate_wave_spec  # noqa: E402
from meta_harness.patch import apply_auto_patch  # noqa: E402
from meta_harness.preflight import (  # noqa: E402
    missing_rebased_paths,
    rebase_config_paths,
    resolve_seeds_path,
    run_preflight,
)
from meta_harness.propose import propose_meta_patch  # noqa: E402
from meta_harness.repair import repair_config_constraints  # noqa: E402
from meta_harness.score import campaign_score_from_run, is_better  # noqa: E402
from workflow_controller.__main__ import load_config  # noqa: E402
from workflow_controller.state import write_json  # noqa: E402

META_TRIALS_DIR = _ROOT / "configs" / "meta_trials"
META_ROOT = _ROOT / "meta"
META_VALIDATE_ATTEMPTS = 3
DEFAULT_SEED_SCORE_FLOOR = -11.0
DEFAULT_QED_PEN_SEED_SCORE_FLOOR = -7.5


def infer_seed_score_floor(config: Mapping[str, Any]) -> float:
    """Default live-elite floor for seed refresh; QED-pen uses f-units (~elite threshold)."""
    metric = config.get("optimization_metric")
    if isinstance(metric, Mapping) and metric.get("kind") == "f2_qed_pen":
        analysis = config.get("analysis") if isinstance(config.get("analysis"), Mapping) else {}
        floor = analysis.get("elite_score_threshold") if isinstance(analysis, Mapping) else None
        if isinstance(floor, (int, float)) and not isinstance(floor, bool):
            return float(floor)
        return DEFAULT_QED_PEN_SEED_SCORE_FLOOR
    return DEFAULT_SEED_SCORE_FLOOR


def _fmt(value: Any, spec: str = "") -> str:
    if value is None:
        return "—"
    if spec:
        try:
            return format(value, spec)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def print_meta_proposal_trace(
    console: Console,
    *,
    trial_id: str,
    series: str,
    baseline_score: dict[str, Any],
    proposal: dict[str, Any],
    proposal_path: Path | None = None,
    diagnosis: dict[str, Any] | None = None,
) -> None:
    """Rich terminal trace for one meta-agent proposal (mirrors run_rounds agent panels)."""
    console.print()
    console.rule(f"[bold]Meta trial {trial_id} · {series}")

    div = baseline_score.get("diversity") or {}
    nov = baseline_score.get("novelty") or {}
    score_table = Table(title="Campaign score (baseline)", show_header=True, header_style="bold")
    score_table.add_column("Axis")
    score_table.add_column("Metric")
    score_table.add_column("Value", justify="right")
    for axis, name, value in [
        ("Potency", "top5pct_mean", _fmt(baseline_score.get("top5pct_mean"), ".3f")),
        ("Potency", "best_dock", _fmt(baseline_score.get("best_dock"), ".3f")),
        ("Potency", "n_docked", baseline_score.get("n_docked")),
        ("Potency", "success_rate_of_docked", _fmt(baseline_score.get("success_rate_of_docked"), ".1%")),
        ("Diversity", "n_scaffolds", div.get("n_scaffolds")),
        ("Diversity", "internal_diversity", _fmt(div.get("internal_diversity"), ".3f")),
        ("Novelty", "exact novel fraction", _fmt(nov.get("fraction_novel_exact"), ".1%")),
        ("Novelty", "mean novelty", _fmt(nov.get("mean_novelty"), ".3f")),
    ]:
        score_table.add_row(axis, name, str(value))
    console.print(score_table)

    diag = diagnosis or proposal.get("diagnosis") or {}
    if diag:
        symptoms = diag.get("symptoms") or []
        changes = diag.get("changes_tried") or {}
        windows = diag.get("windows") or []
        diag_lines = [
            f"symptoms: {', '.join(str(s) for s in symptoms) or '—'}",
            f"changes_tried: {changes.get('one_liner') or '—'}",
            f"windows: {len(windows)} (size={diag.get('window_size')})",
        ]
        for window in windows[-4:]:
            diag_lines.append(
                f"  [{window.get('rounds')}] best_min={_fmt(window.get('best_dock_min'), '.3f')} "
                f"Δrun_best={_fmt(window.get('delta_run_best'), '+.3f')} "
                f"rsi={window.get('rounds_since_improvement_end')} "
                f"stance={window.get('dominant_stance') or '—'} "
                f"scaffolds≈{_fmt(window.get('n_scaffolds_mean'), '.1f')}"
            )
        console.print(Panel("\n".join(diag_lines), title="Diagnosis", border_style="yellow"))

    call = proposal.get("call") or {}
    usage = proposal.get("usage") or {}
    call_line = (
        f"model={proposal.get('model') or call.get('model') or 'n/a'} · "
        f"temp={call.get('temperature', 'n/a')} · "
        f"think={call.get('enable_thinking', False)} · "
        f"tokens={usage.get('total_tokens')} "
        f"(prompt={usage.get('prompt_tokens')}, completion={usage.get('completion_tokens')})"
    )
    console.print(f"[dim]Meta LLM call: {call_line}[/dim]")

    messages = proposal.get("messages") or []
    if messages:
        msg_lines: list[str] = []
        for msg in messages:
            role = msg.get("role", "?")
            content = str(msg.get("content") or "")
            preview = content if len(content) <= 600 else content[:600] + "…"
            msg_lines.append(f"[{role}]\n{preview}")
        console.print(Panel("\n\n".join(msg_lines), title="Meta prompt trace", border_style="cyan"))
    else:
        console.print("[dim]Meta prompt: not recorded[/dim]")

    auto_patch = proposal.get("auto_patch") or {}
    wave = proposal.get("wave")
    suggestions = proposal.get("suggestions") or []
    proposal_lines = [
        f"decision: {proposal.get('decision') or 'n/a'}",
        f"rationale: {proposal.get('rationale') or 'n/a'}",
        f"auto_patch: {json.dumps(auto_patch, sort_keys=True, default=str)}",
        f"wave: {json.dumps(wave, sort_keys=True, default=str) if wave else '—'}",
        f"suggestions: {len(suggestions)}",
    ]
    for sug in suggestions:
        why = (sug.get("why") or "")[:120]
        proposed = (sug.get("proposed") or "")
        prop_preview = proposed if len(proposed) <= 160 else proposed[:160] + "…"
        proposal_lines.append(f"  • {sug.get('path')}: {prop_preview}")
        if why:
            proposal_lines.append(f"      why: {why}")
    raw = str(proposal.get("raw_text") or "")
    if raw:
        raw_preview = raw if len(raw) <= 800 else raw[:800] + "…"
        proposal_lines.append(f"raw_response:\n{raw_preview}")
    console.print(Panel("\n".join(proposal_lines), title="Meta agent trace", border_style="magenta"))
    if proposal_path is not None:
        console.print(f"[dim]Wrote proposal trace → {proposal_path}[/dim]")


def print_meta_decision_trace(
    console: Console,
    *,
    trial_id: str,
    baseline_score: dict[str, Any],
    trial_score: dict[str, Any],
    kept: bool,
) -> None:
    table = Table(title=f"Keep/revert · {trial_id}", show_header=True, header_style="bold")
    table.add_column("Metric")
    table.add_column("Champion", justify="right")
    table.add_column("Trial", justify="right")
    base_div = baseline_score.get("diversity") or {}
    trial_div = trial_score.get("diversity") or {}
    for name, b, t in [
        ("top5pct_mean", baseline_score.get("top5pct_mean"), trial_score.get("top5pct_mean")),
        ("best_dock", baseline_score.get("best_dock"), trial_score.get("best_dock")),
        ("n_docked", baseline_score.get("n_docked"), trial_score.get("n_docked")),
        ("n_scaffolds", base_div.get("n_scaffolds"), trial_div.get("n_scaffolds")),
        ("internal_diversity", base_div.get("internal_diversity"), trial_div.get("internal_diversity")),
    ]:
        table.add_row(name, _fmt(b, ".3f" if isinstance(b, float) else ""),
                      _fmt(t, ".3f" if isinstance(t, float) else ""))
    console.print(table)
    if kept:
        console.print(f"[green bold]KEEP[/green bold] {trial_id} — promote trial config to champion")
    else:
        console.print(f"[yellow bold]REVERT[/yellow bold] {trial_id} — keep current champion")


def _load_run_rounds() -> Any:
    path = _ROOT / "scripts" / "run_rounds.py"
    spec = importlib.util.spec_from_file_location("run_rounds_script", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, default=str) + "\n")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _series_name(config_path: Path, config: dict[str, Any]) -> str:
    run_id = ((config.get("round") or {}).get("run_id")) or config_path.stem
    return str(run_id).replace("/", "_")


def _resolve_run_dir(from_run: Path) -> Path:
    path = from_run if from_run.is_absolute() else (_ROOT / from_run)
    if not path.is_dir():
        raise FileNotFoundError(f"run directory not found: {path}")
    return path.resolve()


def _score_run(run_dir: Path) -> dict[str, Any]:
    score_path = run_dir / "campaign_score.json"
    if score_path.is_file():
        return _read_json(score_path)
    report = run_dir / "multi_round_report.json"
    if report.is_file():
        data = _read_json(report)
        existing = data.get("campaign_score")
        if isinstance(existing, dict) and existing.get("top5pct_mean") is not None:
            return existing
    score = campaign_score_from_run(run_dir)
    write_json(score_path, score)
    return score


def _history_summary(run_dir: Path) -> list[dict[str, Any]]:
    report_path = run_dir / "multi_round_report.json"
    if not report_path.is_file():
        return []
    history = (_read_json(report_path).get("history") or [])
    out: list[dict[str, Any]] = []
    for row in history:
        metrics = row.get("metrics") or {}
        out.append({
            "round_id": row.get("round_id"),
            "best_dock_this_round": metrics.get("best_dock_this_round"),
            "best_dock_in_run": metrics.get("best_dock_in_run"),
            "potency": metrics.get("potency"),
            "diversity": metrics.get("diversity"),
            "novelty": metrics.get("novelty"),
        })
    return out


def _load_prior_trials(series_dir: Path) -> list[dict[str, Any]]:
    path = series_dir / "trials.jsonl"
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def _write_trial_config(
    *,
    champion_config: dict[str, Any],
    auto_patch: dict[str, Any],
    trial_id: str,
    series: str,
    env_file: Path | None,
    source_config_path: Path,
    console: Console | None = None,
) -> tuple[Path, list[str]]:
    patched = apply_auto_patch(champion_config, auto_patch)
    round_block = patched.setdefault("round", {})
    if not isinstance(round_block, dict):
        raise ValueError("round must be an object")
    base_run_id = str(round_block.get("run_id") or series)
    # Strip prior meta suffixes for readability.
    base = base_run_id.split("_meta_")[0]
    round_block["run_id"] = f"{base}_meta_{trial_id}"
    round_block["round_id"] = 1

    META_TRIALS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = META_TRIALS_DIR / f"{series}_{trial_id}.json"
    src_dir = source_config_path.resolve().parent
    # Champion configs live in configs/; trial JSONs live in configs/meta_trials/.
    # Rebase relative paths (seeds_file, models, data, output_root, …) accordingly.
    rebase_config_paths(patched, src_dir=src_dir, dest_dir=out_path.parent)
    repairs = repair_config_constraints(patched)
    if repairs and console is not None:
        for note in repairs:
            console.print(f"[yellow]meta repair:[/yellow] {note}")
    # output_root is a destination directory — create it so path validation does not
    # reject otherwise-valid trial configs (common in propose-only / tmp tests).
    raw_out = patched.get("output_root")
    if isinstance(raw_out, str) and raw_out.strip():
        out_root = Path(raw_out).expanduser()
        if not out_root.is_absolute():
            out_root = (out_path.parent / out_root).resolve()
        try:
            out_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    missing = missing_rebased_paths(patched, out_path.parent)
    if missing:
        raise ValueError(
            "trial config has unresolved paths after rebase:\n  - "
            + "\n  - ".join(missing)
        )
    write_json(out_path, patched)
    load_config(out_path, env_file)
    return out_path, repairs


def _propose_validated_trial(
    *,
    propose: Callable[..., dict[str, Any]],
    console: Console,
    champion_config: dict[str, Any],
    champion_path: Path,
    campaign_score: dict[str, Any],
    prior_trials: list[dict[str, Any]],
    history_summary: list[dict[str, Any]] | None,
    diagnosis: dict[str, Any] | None,
    interrupt: dict[str, Any] | None,
    mode: str,
    run_dir: Path | None,
    env_file: Path | None,
    model: str,
    trial_id: str,
    series: str,
    max_attempts: int = META_VALIDATE_ATTEMPTS,
) -> tuple[dict[str, Any], Path | None, list[str]]:
    """Propose → write/validate; on load failure, re-propose with the error.

    Deterministic ``repair_config_constraints`` runs inside ``_write_trial_config``
    first. Returns ``(proposal, trial_config_path_or_None, repairs)``. Path is None
    when decision is resume/stop/offline_wave or validation retries are exhausted (resume).
    """
    validation_error: str | None = None
    last_proposal: dict[str, Any] = {}
    repairs: list[str] = []
    for attempt in range(1, max_attempts + 1):
        proposal = propose(
            champion_config=champion_config,
            campaign_score=campaign_score,
            prior_trials=prior_trials,
            history_summary=history_summary,
            diagnosis=diagnosis,
            interrupt=interrupt,
            mode=mode,
            run_dir=run_dir,
            config_path=champion_path,
            env_file=env_file,
            model=model,
            validation_error=validation_error,
        )
        last_proposal = proposal
        decision = str(proposal.get("decision") or "resume")
        auto_patch = proposal.get("auto_patch") or {}
        if decision in {"resume", "stop"}:
            return proposal, None, repairs
        if decision == "offline_wave":
            # Validate wave schema only — never write a patched team config.
            try:
                wave = validate_wave_spec(proposal.get("wave"))
                proposal = dict(proposal)
                proposal["wave"] = wave
                proposal["auto_patch"] = {}
                # Ablation isolation: drop any parent not in the resolved candidate pool.
                from meta_harness.propose import (
                    _resolve_wave_parent_candidates,
                    _wave_parents_from_run_only,
                )

                if _wave_parents_from_run_only(champion_config):
                    from meta_harness.offline_wave import _canon

                    allowed = set()
                    for c in _resolve_wave_parent_candidates(
                        champion_config,
                        run_dir=run_dir,
                        config_path=champion_path,
                        max_n=24,
                    ):
                        smi = str(c.get("smiles") or "")
                        if smi:
                            allowed.add(_canon(smi) or smi)
                    parents = list(wave.get("parents") or [])
                    kept = []
                    for p in parents:
                        smi = p.get("smiles") if isinstance(p, dict) else p
                        smi_s = str(smi or "")
                        key = _canon(smi_s) or smi_s
                        if key in allowed:
                            kept.append(p)
                    if len(kept) < 2:
                        raise ValueError(
                            "ablation isolation: wave.parents must use ≥2 SMILES from "
                            "run-local / configured seed candidates "
                            f"(kept={len(kept)}, allowed={len(allowed)})"
                        )
                    if len(kept) != len(parents):
                        wave = dict(wave)
                        wave["parents"] = kept
                        proposal["wave"] = validate_wave_spec(wave)
                        console.print(
                            f"[yellow]meta:[/yellow] stripped "
                            f"{len(parents) - len(kept)} non-ablation wave parents"
                        )
                return proposal, None, repairs
            except ValueError as exc:
                validation_error = str(exc)
                console.print(
                    f"[yellow]meta validate:[/yellow] attempt {attempt}/{max_attempts} "
                    f"failed: {validation_error}"
                )
                last_proposal = dict(proposal)
                last_proposal["validation_error"] = validation_error
                last_proposal["validation_attempt"] = attempt
                continue
        if decision == "escape":
            # Optional wave + required force_escape_rounds patch → write trial config.
            try:
                proposal = dict(proposal)
                if proposal.get("wave"):
                    proposal["wave"] = validate_wave_spec(proposal.get("wave"))
                auto_patch = dict(proposal.get("auto_patch") or {})
                planner_patch = dict(auto_patch.get("planner") or {})
                planner_patch.setdefault("escape_budget_enabled", True)
                default_rounds = 5
                try:
                    default_rounds = int(
                        (champion_config.get("planner") or {}).get(
                            "escape_force_default_rounds", 5
                        )
                    )
                except (TypeError, ValueError):
                    default_rounds = 5
                planner_patch.setdefault("force_escape_rounds", default_rounds)
                auto_patch = {"planner": planner_patch}
                proposal["auto_patch"] = auto_patch
            except ValueError as exc:
                validation_error = str(exc)
                console.print(
                    f"[yellow]meta validate:[/yellow] attempt {attempt}/{max_attempts} "
                    f"failed: {validation_error}"
                )
                last_proposal = dict(proposal)
                last_proposal["validation_error"] = validation_error
                last_proposal["validation_attempt"] = attempt
                continue
            auto_patch = proposal.get("auto_patch") or {}
        try:
            path, repairs = _write_trial_config(
                champion_config=champion_config,
                auto_patch=auto_patch,
                trial_id=trial_id if attempt == 1 else f"{trial_id}_r{attempt}",
                series=series,
                env_file=env_file,
                source_config_path=champion_path,
                console=console,
            )
            if attempt > 1:
                console.print(
                    f"[green]meta validate:[/green] accepted patch on attempt {attempt}"
                )
            return proposal, path, repairs
        except (ValueError, FileNotFoundError, OSError) as exc:
            validation_error = str(exc)
            console.print(
                f"[yellow]meta validate:[/yellow] attempt {attempt}/{max_attempts} "
                f"failed: {validation_error}"
            )
            last_proposal = dict(proposal)
            last_proposal["validation_error"] = validation_error
            last_proposal["validation_attempt"] = attempt

    console.print(
        "[red]meta validate:[/red] exhausted retries; falling back to resume "
        "(no auto_patch applied)"
    )
    last_proposal["decision"] = "resume"
    last_proposal["auto_patch"] = {}
    last_proposal["wave"] = None
    last_proposal["validation_exhausted"] = True
    return last_proposal, None, repairs


def _execute_offline_wave(
    *,
    console: Console,
    proposal: Mapping[str, Any],
    champion_config: Mapping[str, Any],
    champion_path: Path,
    series_dir: Path,
    trial_id: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run a validated offline wave and optionally merge promotes into seeds."""
    wave = dict(proposal.get("wave") or {})
    if dry_run:
        wave["dry_run"] = True
    wave = validate_wave_spec(wave)
    out_dir = series_dir / "waves" / trial_id
    waves_root = series_dir / "waves"
    prior = (
        [p for p in waves_root.iterdir() if p.is_dir()]
        if waves_root.is_dir()
        else []
    )
    seeds_path = resolve_seeds_path(champion_config, champion_path)
    n_parents = len(wave.get("parents") or [])
    console.print(
        Panel(
            f"recipe={wave['recipe']}\n"
            f"score_metric={wave.get('score_metric')}\n"
            f"dock_budget={wave['dock_budget']}\n"
            f"promote_threshold={wave['promote_threshold']}\n"
            f"parents={n_parents}\n"
            f"dry_run={wave['dry_run']}\n"
            f"force={wave.get('force')}\n"
            f"seeds={seeds_path or '—'}\n"
            f"out={out_dir}",
            title=f"Meta · offline_wave {trial_id}",
            border_style="cyan",
        )
    )
    result = run_offline_wave(
        wave,
        out_dir=out_dir,
        seeds_path=seeds_path if not wave["dry_run"] else None,
        history_path=series_dir / "wave_queue_hashes.jsonl",
        prior_wave_dirs=prior,
    )
    console.print(
        f"[meta] wave status={result.get('status')} "
        f"candidates={result.get('n_candidates')} "
        f"queue={result.get('n_dock_queue')} "
        f"docked={result.get('n_docked')} "
        f"best={_fmt(result.get('best_dock'), '.3f')} "
        f"promoted={result.get('n_promoted')} "
        f"hash={(result.get('queue_hash') or '')[:12]}"
    )
    if result.get("status") == "skipped_duplicate":
        console.print(
            "[yellow]meta wave:[/yellow] identical dock queue already ran — skipped "
            "(set wave.force=true to override)"
        )
    if result.get("status") == "empty_queue":
        console.print(
            "[yellow]meta wave:[/yellow] empty dock queue after ban — parents look mined; "
            "next meta step should restart (not repeat the same offline_wave)"
        )
    return result


def _read_interrupt(run_dir: Path) -> dict[str, Any] | None:
    path = run_dir / "meta_interrupt.json"
    if not path.is_file():
        report = run_dir / "multi_round_report.json"
        if report.is_file():
            data = _read_json(report)
            interrupt = data.get("interrupt")
            return interrupt if isinstance(interrupt, dict) else None
        return None
    data = _read_json(path)
    return data if isinstance(data, dict) else None


def _discover_run_dir(config_path: Path, *, run_id: str | None = None) -> Path:
    config = _read_json(config_path)
    output_root = Path(config.get("output_root") or "../runs")
    if not output_root.is_absolute():
        output_root = (config_path.parent / output_root).resolve()
    if run_id:
        path = output_root / run_id
        if not path.is_dir():
            raise FileNotFoundError(f"run directory not found: {path}")
        return path
    # ``run_rounds`` starts fresh experiments through ``_fresh_run``, which
    # truncates the configured ID before appending its UUID suffix.
    prefix = str((config.get("round") or {}).get("run_id") or "")[:67]
    candidates = sorted(
        (p for p in output_root.glob(f"{prefix}*") if p.is_dir()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        raise FileNotFoundError(f"no run directories matching {prefix}* under {output_root}")
    return candidates[0]


def _run_campaign(
    run_multi_round: Callable[..., int],
    *,
    config_path: Path,
    rounds: int,
    env_file: Path | None,
    verbose: bool,
    interrupt_rsi: int | None = None,
    run_id: str | None = None,
    start_round: int = 1,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "config_path": config_path,
        "rounds": rounds,
        "env_file": env_file,
        "run_id": run_id,
        "start_round": start_round,
        "verbose": verbose,
        "seeds_file": None,
    }
    # Older mocked callables may not accept interrupt_rsi.
    try:
        code = run_multi_round(**kwargs, interrupt_rsi=interrupt_rsi)
    except TypeError:
        code = run_multi_round(**kwargs)
    if code not in {0, 2}:
        raise RuntimeError(f"campaign exited with code {code} for {config_path}")
    run_dir = _discover_run_dir(config_path, run_id=run_id)
    # If we started fresh, discover by mtime prefix (run_id unknown until after).
    if run_id is None:
        run_dir = _discover_run_dir(config_path, run_id=None)
    interrupt = _read_interrupt(run_dir)
    return {
        "run_dir": run_dir,
        "run_id": run_dir.name,
        "interrupt": interrupt,
        "exit_code": code,
    }


def run_meta_loop(
    *,
    config_path: Path,
    rounds: int,
    trials: int,
    env_file: Path | None,
    from_run: Path | None,
    propose_only: bool,
    verbose: bool,
    model: str,
    diversity_factor: float,
    refresh_seeds: bool = True,
    harvest_archive: bool = True,
    seed_score_floor: float | None = None,
    interrupt_rsi: int = 20,
    from_proposal: Path | None = None,
    run_campaign_fn: Callable[..., Any] | None = None,
    propose_fn: Callable[..., dict[str, Any]] | None = None,
    preflight_fn: Callable[..., dict[str, Any]] | None = None,
) -> int:
    console = Console()
    champion_path = config_path.resolve()
    champion_config = _read_json(champion_path)
    if seed_score_floor is None:
        seed_score_floor = infer_seed_score_floor(champion_config)
    series = _series_name(champion_path, champion_config)
    series_dir = META_ROOT / series
    series_dir.mkdir(parents=True, exist_ok=True)

    if from_proposal is not None:
        if from_run is not None:
            raise ValueError("Use either --from-proposal or --from-run, not both")
        proposal_path = from_proposal if from_proposal.is_absolute() else (_ROOT / from_proposal)
        proposal = _read_json(proposal_path)
        decision = str(proposal.get("decision") or "restart")
        auto_patch = proposal.get("auto_patch") or {}
        if decision != "restart":
            raise ValueError(
                f"--from-proposal expects decision=restart; got {decision!r} in {proposal_path}"
            )
        trial_id = str(proposal.get("trial_id") or proposal_path.stem)
        if not trial_id.startswith("from_"):
            trial_id = f"from_{trial_id}"
        console.print(
            Panel(
                f"proposal={proposal_path}\n"
                f"trial_id={trial_id}\n"
                f"auto_patch keys={list(auto_patch.keys())}\n"
                f"rationale: {(proposal.get('rationale') or 'n/a')[:300]}",
                title="Meta · resume from saved proposal",
                border_style="magenta",
            )
        )
        new_path, repairs = _write_trial_config(
            champion_config=champion_config,
            auto_patch=auto_patch,
            trial_id=trial_id,
            series=series,
            env_file=env_file,
            source_config_path=champion_path,
            console=console,
        )
        _append_jsonl(series_dir / "trials.jsonl", {
            "trial_id": trial_id,
            "created_at": _utc_now(),
            "mode": "from_proposal",
            "decision": "restart",
            "auto_patch": auto_patch,
            "repairs": repairs,
            "proposal_path": str(proposal_path),
            "trial_config": str(new_path),
            "source_run": proposal.get("run_dir"),
            "rationale": proposal.get("rationale"),
        })
        champion_path = new_path
        champion_config = _read_json(new_path)
        console.print(f"[meta] applied proposal → {new_path}")

    champion_pointer = series_dir / "champion.json"
    write_json(champion_pointer, {
        "config": str(champion_path),
        "updated_at": _utc_now(),
    })

    run_rounds = None if run_campaign_fn is not None else _load_run_rounds()
    do_preflight = preflight_fn or run_preflight

    def _preflight_before_launch(cfg_path: Path, cfg: dict[str, Any], label: str) -> None:
        if not refresh_seeds and not harvest_archive:
            console.print(f"[dim]Preflight skipped ({label})[/dim]")
            return
        console.print(
            Panel(
                f"refresh_seeds={refresh_seeds} · harvest_archive={harvest_archive}\n"
                f"seed_score_floor={seed_score_floor}\nconfig={cfg_path}",
                title=f"Meta · preflight before {label}",
                border_style="white",
            )
        )
        result = do_preflight(
            cfg,
            cfg_path,
            refresh_seeds=refresh_seeds,
            harvest_archive=harvest_archive,
            live_score_floor=seed_score_floor,
        )
        write_json(series_dir / f"preflight_{label.replace(' ', '_')}.json", {
            "at": _utc_now(),
            "label": label,
            "result": result,
        })
        seeds_info = result.get("refresh_seeds") or {}
        archive_info = result.get("harvest_archive") or {}
        if seeds_info.get("skipped"):
            console.print(f"[meta] seeds: skipped ({seeds_info.get('reason')})")
        else:
            console.print(f"[meta] seeds: {seeds_info.get('out')}")
        if archive_info.get("skipped"):
            console.print(f"[meta] archive: skipped ({archive_info.get('reason')})")
        else:
            console.print(
                f"[meta] archive: {archive_info.get('out')} · "
                f"members={archive_info.get('members')} sources={archive_info.get('sources')}"
            )
            if not archive_info.get("global_backtrack_enabled"):
                console.print(
                    "[yellow]Note: planner.global_backtrack is false — archive file was "
                    "refilled but this config will not load it unless enabled.[/yellow]"
                )

    def _normalize_launch_result(result: Any, cfg_path: Path) -> dict[str, Any]:
        if isinstance(result, dict) and "run_dir" in result:
            run_dir = Path(result["run_dir"])
            interrupt = result.get("interrupt")
            if interrupt is None:
                interrupt = _read_interrupt(run_dir)
            return {
                "run_dir": run_dir,
                "run_id": result.get("run_id") or run_dir.name,
                "interrupt": interrupt,
                "exit_code": result.get("exit_code", 0),
            }
        if isinstance(result, Path):
            return {
                "run_dir": result,
                "run_id": result.name,
                "interrupt": _read_interrupt(result),
                "exit_code": 0,
            }
        raise TypeError(f"launch must return Path or dict, got {type(result)}")

    def _default_run(
        cfg: Path,
        *,
        rounds_n: int | None = None,
        interrupt: int | None = None,
        run_id: str | None = None,
        start_round: int = 1,
    ) -> dict[str, Any]:
        assert run_rounds is not None
        return _run_campaign(
            run_rounds.run_multi_round,
            config_path=cfg,
            rounds=rounds if rounds_n is None else rounds_n,
            env_file=env_file,
            verbose=verbose,
            interrupt_rsi=interrupt,
            run_id=run_id,
            start_round=start_round,
        )

    def _raw_launch(cfg: Path, **kwargs: Any) -> Any:
        if run_campaign_fn is not None:
            try:
                return run_campaign_fn(cfg, **kwargs)
            except TypeError:
                return run_campaign_fn(cfg)
        return _default_run(cfg, **kwargs)

    propose = propose_fn or propose_meta_patch
    rsi_threshold = interrupt_rsi if interrupt_rsi and interrupt_rsi > 0 else None

    def _handle_rsi_interrupt(
        *,
        run_dir: Path,
        interrupt: dict[str, Any],
        cfg_path: Path,
        cfg: dict[str, Any],
        label: str,
        end_round: int,
    ) -> tuple[str, Path, dict[str, Any], dict[str, Any] | None]:
        """Return (decision, run_dir, cfg, new_cfg_path_if_restart)."""
        score = _score_run(run_dir)
        diagnosis = build_campaign_diagnosis(
            run_dir,
            prior_trials=_load_prior_trials(series_dir),
            campaign_score=score,
            window_size=5,
            champion_config=cfg,
        )
        trial_id = f"interrupt_{label}_{uuid.uuid4().hex[:8]}"
        write_json(series_dir / f"diagnosis_{trial_id}.json", diagnosis)
        proposal, new_path, repairs = _propose_validated_trial(
            propose=propose,
            console=console,
            champion_config=cfg,
            champion_path=cfg_path,
            campaign_score=score,
            prior_trials=_load_prior_trials(series_dir),
            history_summary=_history_summary(run_dir),
            diagnosis=diagnosis,
            interrupt=interrupt,
            mode="rsi_interrupt",
            run_dir=run_dir,
            env_file=env_file,
            model=model,
            trial_id=trial_id,
            series=series,
        )
        proposal_path = series_dir / f"proposal_{trial_id}.json"
        write_json(proposal_path, {
            "trial_id": trial_id,
            "created_at": _utc_now(),
            "mode": "rsi_interrupt",
            "interrupt": interrupt,
            "decision": proposal.get("decision"),
            "rationale": proposal.get("rationale"),
            "auto_patch": proposal.get("auto_patch") or {},
            "wave": proposal.get("wave"),
            "suggestions": proposal.get("suggestions") or [],
            "repairs": repairs,
            "validation_error": proposal.get("validation_error"),
            "validation_exhausted": proposal.get("validation_exhausted"),
            "usage": proposal.get("usage"),
            "model": proposal.get("model"),
            "call": proposal.get("call"),
            "messages": proposal.get("messages"),
            "raw_text": proposal.get("raw_text"),
            "diagnosis": proposal.get("diagnosis") or diagnosis,
            "run_dir": str(run_dir),
            "trial_config": str(new_path) if new_path else None,
        })
        print_meta_proposal_trace(
            console,
            trial_id=trial_id,
            series=series,
            baseline_score=score,
            proposal=proposal,
            proposal_path=proposal_path,
            diagnosis=diagnosis,
        )
        decision = str(proposal.get("decision") or "resume")
        console.print(
            Panel(
                f"decision={decision}\nrsi={interrupt.get('rsi')} "
                f"threshold={interrupt.get('threshold')} round={interrupt.get('round_id')}\n"
                f"rationale: {proposal.get('rationale') or 'n/a'}",
                title="Meta · RSI interrupt decision",
                border_style="magenta",
            )
        )
        for suggestion in proposal.get("suggestions") or []:
            _append_jsonl(series_dir / "suggestions.jsonl", {
                "id": f"{trial_id}_{suggestion['path'].replace('.', '_')}",
                "trial_id": trial_id,
                "created_at": _utc_now(),
                "path": suggestion["path"],
                "proposed": suggestion["proposed"],
                "why": suggestion.get("why") or "",
                "rationale": proposal.get("rationale") or "",
                "status": "pending",
                "mode": "rsi_interrupt",
                "champion_config": str(cfg_path),
            })
        wave_result = None
        if decision == "offline_wave":
            wave_result = _execute_offline_wave(
                console=console,
                proposal=proposal,
                champion_config=cfg,
                champion_path=cfg_path,
                series_dir=series_dir,
                trial_id=trial_id,
            )
            write_json(series_dir / f"wave_{trial_id}.json", wave_result)
        if decision == "escape" and proposal.get("wave"):
            wave_result = _execute_offline_wave(
                console=console,
                proposal=proposal,
                champion_config=cfg,
                champion_path=cfg_path,
                series_dir=series_dir,
                trial_id=f"{trial_id}_escape",
            )
            write_json(series_dir / f"wave_{trial_id}_escape.json", wave_result)
        _append_jsonl(series_dir / "trials.jsonl", {
            "trial_id": trial_id,
            "created_at": _utc_now(),
            "mode": "rsi_interrupt",
            "decision": decision,
            "interrupt": interrupt,
            "auto_patch": proposal.get("auto_patch") or {},
            "wave": proposal.get("wave"),
            "wave_result": {
                "status": (wave_result or {}).get("status"),
                "best_dock": (wave_result or {}).get("best_dock"),
                "n_promoted": (wave_result or {}).get("n_promoted"),
                "out_dir": (wave_result or {}).get("out_dir"),
            } if wave_result else None,
            "repairs": repairs,
            "suggestions_count": len(proposal.get("suggestions") or []),
            "run_dir": str(run_dir),
            "baseline_score": score,
            "rationale": proposal.get("rationale"),
            "proposal_path": str(proposal_path),
            "trial_config": str(new_path) if new_path else None,
            "validation_exhausted": bool(proposal.get("validation_exhausted")),
        })

        if decision == "stop":
            return "stop", run_dir, cfg, None
        if decision == "offline_wave":
            # After a wave, resume the same run with refreshed seeds available next round.
            next_round = int(interrupt.get("next_round_id") or (int(interrupt.get("round_id") or 0) + 1))
            remaining = end_round - next_round + 1
            if remaining <= 0:
                return "resume", run_dir, cfg, None
            console.print(
                f"[meta] offline_wave done; resuming {run_dir.name} from round {next_round} "
                f"({remaining} rounds left; RSI interrupt disarmed)"
            )
            result = _normalize_launch_result(
                _raw_launch(
                    cfg_path,
                    rounds_n=remaining,
                    interrupt=None,
                    run_id=str(interrupt.get("run_id") or run_dir.name),
                    start_round=next_round,
                ),
                cfg_path,
            )
            return "resume", result["run_dir"], cfg, None
        if decision == "escape":
            # Escape always restarts with force_escape_rounds so the live budget applies.
            if new_path is None:
                console.print(
                    "[yellow]meta:[/yellow] escape decision missing trial config; "
                    "falling back to resume"
                )
            else:
                console.print(
                    f"[meta] escape → restart with force_escape_rounds "
                    f"from {Path(new_path).name}"
                )
                new_cfg = _read_json(new_path)
                return "restart", run_dir, new_cfg, new_path
        if decision == "resume" or new_path is None:
            next_round = int(interrupt.get("next_round_id") or (int(interrupt.get("round_id") or 0) + 1))
            remaining = end_round - next_round + 1
            if remaining <= 0:
                return "resume", run_dir, cfg, None
            console.print(
                f"[meta] resuming {run_dir.name} from round {next_round} "
                f"({remaining} rounds left; RSI interrupt disarmed)"
            )
            result = _normalize_launch_result(
                _raw_launch(
                    cfg_path,
                    rounds_n=remaining,
                    interrupt=None,
                    run_id=str(interrupt.get("run_id") or run_dir.name),
                    start_round=next_round,
                ),
                cfg_path,
            )
            return "resume", result["run_dir"], cfg, None

        new_cfg = _read_json(new_path)
        return "restart", run_dir, new_cfg, new_path

    def _launch_with_rsi(
        cfg_path: Path,
        cfg: dict[str, Any],
        label: str,
        *,
        do_preflight: bool = True,
    ) -> tuple[Path, str, Path, dict[str, Any]]:
        """Launch a campaign; handle RSI interrupt.

        Returns (run_dir, terminal_decision, effective_config_path, effective_config).
        """
        effective_path, effective_cfg = cfg_path, cfg
        if do_preflight:
            _preflight_before_launch(cfg_path, cfg, label)
        console.print(
            Panel(
                f"config={cfg_path}\nrounds={rounds}\ninterrupt_rsi={rsi_threshold}",
                title=f"Meta · launching {label}",
                border_style="green" if label == "champion" else "blue",
            )
        )
        result = _normalize_launch_result(
            _raw_launch(cfg_path, rounds_n=rounds, interrupt=rsi_threshold),
            cfg_path,
        )
        run_dir = result["run_dir"]
        interrupt = result.get("interrupt")
        if not interrupt:
            return run_dir, "completed", effective_path, effective_cfg

        decision, run_dir, new_cfg, new_path = _handle_rsi_interrupt(
            run_dir=run_dir,
            interrupt=interrupt,
            cfg_path=cfg_path,
            cfg=cfg,
            label=label,
            end_round=rounds,
        )
        if decision == "stop":
            return run_dir, "stop", effective_path, effective_cfg
        if decision == "resume":
            return run_dir, "completed", effective_path, effective_cfg
        # restart → launch replacement campaign (full rounds, interrupt armed)
        assert new_path is not None
        effective_path, effective_cfg = new_path, new_cfg
        _preflight_before_launch(new_path, new_cfg, f"{label}_restart")
        console.print(
            Panel(
                f"config={new_path}\nrounds={rounds}\ninterrupt_rsi={rsi_threshold}",
                title=f"Meta · restart after RSI ({label})",
                border_style="blue",
            )
        )
        restarted = _normalize_launch_result(
            _raw_launch(new_path, rounds_n=rounds, interrupt=rsi_threshold),
            new_path,
        )
        # If the restarted campaign also interrupts, resume-only once (no nested restart loops).
        if restarted.get("interrupt"):
            d2, run2, _cfg2, _path2 = _handle_rsi_interrupt(
                run_dir=restarted["run_dir"],
                interrupt=restarted["interrupt"],
                cfg_path=new_path,
                cfg=new_cfg,
                label=f"{label}_restart",
                end_round=rounds,
            )
            if d2 == "stop":
                return run2, "stop", effective_path, effective_cfg
            return run2, "restart", effective_path, effective_cfg
        return restarted["run_dir"], "restart", effective_path, effective_cfg

    if from_run is not None:
        baseline_run = _resolve_run_dir(from_run)
        baseline_terminal = "completed"
        current_champion_path = champion_path
        current_champion_config = champion_config
    else:
        baseline_run, baseline_terminal, current_champion_path, current_champion_config = (
            _launch_with_rsi(champion_path, champion_config, "champion")
        )
        if baseline_terminal == "stop":
            console.print("[yellow]Meta stopped after champion RSI interrupt.[/yellow]")
            return 0

    baseline_score = _score_run(baseline_run)
    write_json(series_dir / "baseline_score.json", {
        "run_dir": str(baseline_run),
        "score": baseline_score,
        "at": _utc_now(),
    })
    console.print(
        f"[meta] baseline top5pct_mean={_fmt(baseline_score.get('top5pct_mean'), '.3f')} "
        f"best={_fmt(baseline_score.get('best_dock'), '.3f')} run={baseline_run.name}"
    )

    prior = _load_prior_trials(series_dir)
    history = _history_summary(baseline_run)
    current_score = baseline_score
    current_run_dir = baseline_run

    for trial_index in range(1, trials + 1):
        trial_id = f"t{trial_index:02d}_{uuid.uuid4().hex[:8]}"
        console.print(f"[meta] proposing trial {trial_id}")
        diagnosis = build_campaign_diagnosis(
            current_run_dir,
            prior_trials=prior,
            campaign_score=current_score,
            window_size=5,
            champion_config=current_champion_config,
        )
        write_json(series_dir / f"diagnosis_{trial_id}.json", diagnosis)
        proposal, trial_config_path, repairs = _propose_validated_trial(
            propose=propose,
            console=console,
            champion_config=current_champion_config,
            champion_path=Path(current_champion_path),
            campaign_score=current_score,
            prior_trials=prior,
            history_summary=history,
            diagnosis=diagnosis,
            interrupt=None,
            mode="end_of_campaign",
            run_dir=current_run_dir,
            env_file=env_file,
            model=model,
            trial_id=trial_id,
            series=series,
        )

        suggestions = proposal.get("suggestions") or []
        for suggestion in suggestions:
            _append_jsonl(series_dir / "suggestions.jsonl", {
                "id": f"{trial_id}_{suggestion['path'].replace('.', '_')}",
                "trial_id": trial_id,
                "created_at": _utc_now(),
                "path": suggestion["path"],
                "proposed": suggestion["proposed"],
                "why": suggestion.get("why") or "",
                "rationale": proposal.get("rationale") or "",
                "status": "pending",
                "baseline_run": str(baseline_run),
                "champion_config": str(current_champion_path),
            })

        auto_patch = proposal.get("auto_patch") or {}
        decision = str(proposal.get("decision") or "restart")
        proposal_path = series_dir / f"proposal_{trial_id}.json"
        write_json(proposal_path, {
            "trial_id": trial_id,
            "created_at": _utc_now(),
            "mode": "end_of_campaign",
            "decision": decision,
            "rationale": proposal.get("rationale"),
            "auto_patch": auto_patch,
            "wave": proposal.get("wave"),
            "suggestions": suggestions,
            "repairs": repairs,
            "validation_error": proposal.get("validation_error"),
            "validation_exhausted": proposal.get("validation_exhausted"),
            "usage": proposal.get("usage"),
            "model": proposal.get("model"),
            "call": proposal.get("call"),
            "messages": proposal.get("messages"),
            "raw_text": proposal.get("raw_text"),
            "baseline_score": current_score,
            "champion_config": str(current_champion_path),
            "diagnosis": proposal.get("diagnosis") or diagnosis,
            "run_dir": str(current_run_dir),
            "trial_config": str(trial_config_path) if trial_config_path else None,
        })
        print_meta_proposal_trace(
            console,
            trial_id=trial_id,
            series=series,
            baseline_score=current_score,
            proposal=proposal,
            proposal_path=proposal_path,
            diagnosis=diagnosis,
        )

        if decision == "stop":
            row = {
                "trial_id": trial_id,
                "created_at": _utc_now(),
                "champion_config": str(current_champion_path),
                "decision": "stop",
                "auto_patch": auto_patch,
                "repairs": repairs,
                "suggestions_count": len(suggestions),
                "kept": False,
                "baseline_score": current_score,
                "rationale": proposal.get("rationale"),
                "proposal_path": str(proposal_path),
            }
            _append_jsonl(series_dir / "trials.jsonl", row)
            console.print("[yellow]Meta decided stop — ending series.[/yellow]")
            break

        if decision == "offline_wave":
            if propose_only:
                row = {
                    "trial_id": trial_id,
                    "created_at": _utc_now(),
                    "champion_config": str(current_champion_path),
                    "decision": decision,
                    "auto_patch": {},
                    "wave": proposal.get("wave"),
                    "suggestions_count": len(suggestions),
                    "kept": False,
                    "propose_only": True,
                    "baseline_score": current_score,
                    "rationale": proposal.get("rationale"),
                    "proposal_path": str(proposal_path),
                }
                _append_jsonl(series_dir / "trials.jsonl", row)
                console.print(
                    Panel(
                        f"wave={json.dumps(proposal.get('wave'), sort_keys=True)}\n"
                        f"proposal → {proposal_path}",
                        title="Meta · propose-only offline_wave",
                        border_style="cyan",
                    )
                )
                return 0
            wave_result = _execute_offline_wave(
                console=console,
                proposal=proposal,
                champion_config=current_champion_config,
                champion_path=Path(current_champion_path),
                series_dir=series_dir,
                trial_id=trial_id,
            )
            write_json(series_dir / f"wave_{trial_id}.json", wave_result)
            row = {
                "trial_id": trial_id,
                "created_at": _utc_now(),
                "champion_config": str(current_champion_path),
                "decision": decision,
                "auto_patch": {},
                "wave": proposal.get("wave"),
                "wave_result": {
                    "status": wave_result.get("status"),
                    "best_dock": wave_result.get("best_dock"),
                    "n_promoted": wave_result.get("n_promoted"),
                    "n_success_le155": wave_result.get("n_success_le155"),
                    "out_dir": wave_result.get("out_dir"),
                },
                "suggestions_count": len(suggestions),
                "kept": bool((wave_result.get("n_promoted") or 0) > 0),
                "baseline_score": current_score,
                "rationale": proposal.get("rationale"),
                "proposal_path": str(proposal_path),
            }
            _append_jsonl(series_dir / "trials.jsonl", row)
            prior.append(row)
            # Soft/LE hit ends the series; otherwise continue meta trials with refreshed seeds.
            score_metric = str(
                (proposal.get("wave") or {}).get("score_metric")
                or wave_result.get("score_metric")
                or "docking"
            )
            soft = None
            planner = current_champion_config.get("planner")
            if isinstance(planner, dict):
                try:
                    soft = float(planner.get("soft_threshold"))
                except (TypeError, ValueError):
                    soft = None
            best_wave = wave_result.get("best_dock")
            hit_soft = (
                score_metric == "f2_qed_pen"
                and soft is not None
                and best_wave is not None
                and float(best_wave) <= soft
            )
            hit_le = (wave_result.get("n_success_le155") or 0) > 0
            if hit_soft or hit_le:
                label = (
                    f"f≤{soft:g}" if hit_soft and soft is not None else "≤−15.5"
                )
                console.print(
                    f"[green bold]offline_wave hit {label} — ending meta series.[/green bold]"
                )
                break
            continue

        if decision == "escape":
            wave_result = None
            if proposal.get("wave") and not propose_only:
                wave_result = _execute_offline_wave(
                    console=console,
                    proposal=proposal,
                    champion_config=current_champion_config,
                    champion_path=Path(current_champion_path),
                    series_dir=series_dir,
                    trial_id=f"{trial_id}_escape",
                )
                write_json(series_dir / f"wave_{trial_id}_escape.json", wave_result)
            if propose_only or trial_config_path is None:
                row = {
                    "trial_id": trial_id,
                    "created_at": _utc_now(),
                    "champion_config": str(current_champion_path),
                    "trial_config": str(trial_config_path) if trial_config_path else None,
                    "decision": decision,
                    "auto_patch": auto_patch,
                    "wave": proposal.get("wave"),
                    "wave_result": {
                        "status": (wave_result or {}).get("status"),
                        "best_dock": (wave_result or {}).get("best_dock"),
                        "n_promoted": (wave_result or {}).get("n_promoted"),
                        "out_dir": (wave_result or {}).get("out_dir"),
                    } if wave_result else None,
                    "suggestions_count": len(suggestions),
                    "kept": False,
                    "propose_only": bool(propose_only),
                    "baseline_score": current_score,
                    "rationale": proposal.get("rationale"),
                    "proposal_path": str(proposal_path),
                }
                _append_jsonl(series_dir / "trials.jsonl", row)
                if propose_only:
                    return 0
                console.print(
                    "[yellow]meta:[/yellow] escape missing trial config; skipping launch"
                )
                prior.append(row)
                continue
            # Fall through to normal restart/launch with force_escape_rounds patch.
            console.print(
                f"[meta] escape → launch trial with force_escape_rounds "
                f"({auto_patch.get('planner', {}).get('force_escape_rounds')})"
            )

        if decision == "resume" or trial_config_path is None or not auto_patch:
            skip_reason = (
                "validation_exhausted"
                if proposal.get("validation_exhausted")
                else "resume_or_empty_auto_patch"
            )
            console.print(
                f"[yellow]trial {trial_id}: decision={decision}; "
                f"skipped ({skip_reason}); suggestions={len(suggestions)}[/yellow]"
            )
            row = {
                "trial_id": trial_id,
                "created_at": _utc_now(),
                "champion_config": str(current_champion_path),
                "decision": decision,
                "auto_patch": auto_patch,
                "repairs": repairs,
                "suggestions_count": len(suggestions),
                "kept": False,
                "skipped": skip_reason,
                "baseline_score": current_score,
                "proposal_path": str(proposal_path),
            }
            _append_jsonl(series_dir / "trials.jsonl", row)
            prior.append(row)
            if propose_only:
                break
            continue

        console.print(f"[meta] wrote trial config {trial_config_path}")

        if propose_only:
            row = {
                "trial_id": trial_id,
                "created_at": _utc_now(),
                "champion_config": str(current_champion_path),
                "trial_config": str(trial_config_path),
                "decision": decision,
                "auto_patch": auto_patch,
                "repairs": repairs,
                "suggestions_count": len(suggestions),
                "kept": False,
                "propose_only": True,
                "baseline_score": current_score,
                "rationale": proposal.get("rationale"),
                "proposal_path": str(proposal_path),
            }
            _append_jsonl(series_dir / "trials.jsonl", row)
            console.print(
                Panel(
                    f"suggestions → {series_dir / 'suggestions.jsonl'}\n"
                    f"proposal → {proposal_path}\n"
                    f"trial config → {trial_config_path}",
                    title="Meta · propose-only complete",
                    border_style="cyan",
                )
            )
            return 0

        trial_cfg = _read_json(trial_config_path)
        trial_run, trial_terminal, effective_trial_path, effective_trial_cfg = _launch_with_rsi(
            trial_config_path,
            trial_cfg,
            f"trial_{trial_id}",
        )
        if trial_terminal == "stop":
            console.print("[yellow]Meta stopped after trial RSI interrupt.[/yellow]")
            return 0
        trial_score = _score_run(trial_run)
        kept = is_better(
            current_score,
            trial_score,
            factor=diversity_factor,
        )
        row = {
            "trial_id": trial_id,
            "created_at": _utc_now(),
            "champion_config": str(current_champion_path),
            "trial_config": str(effective_trial_path),
            "decision": decision,
            "run_id": trial_run.name,
            "run_dir": str(trial_run),
            "auto_patch": auto_patch,
            "suggestions_count": len(suggestions),
            "baseline_score": current_score,
            "trial_score": trial_score,
            "kept": kept,
            "rationale": proposal.get("rationale"),
            "proposal_path": str(proposal_path),
        }
        _append_jsonl(series_dir / "trials.jsonl", row)
        prior.append(row)
        print_meta_decision_trace(
            console,
            trial_id=trial_id,
            baseline_score=current_score,
            trial_score=trial_score,
            kept=kept,
        )

        if kept:
            champion_out = META_TRIALS_DIR / f"{series}_champion.json"
            champion_out.write_text(
                json.dumps(effective_trial_cfg, indent=2) + "\n",
                encoding="utf-8",
            )
            current_champion_path = champion_out
            current_champion_config = effective_trial_cfg
            current_score = trial_score
            current_run_dir = trial_run
            history = _history_summary(trial_run)
            write_json(champion_pointer, {
                "config": str(current_champion_path),
                "run_dir": str(trial_run),
                "score": current_score,
                "updated_at": _utc_now(),
                "trial_id": trial_id,
            })

    console.print(f"[green]Meta done.[/green] series log: {series_dir}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run campaign → meta LLM config patch → re-run → keep/revert."
    )
    parser.add_argument("--config", type=Path, required=True, help="Champion team JSON")
    parser.add_argument("--rounds", type=int, default=40, help="Rounds per campaign (default 40)")
    parser.add_argument("--trials", type=int, default=4, help="Meta trials after baseline (default 4)")
    parser.add_argument("--env-file", type=Path, help="Dotenv with NRP_LLM_API_KEY")
    parser.add_argument(
        "--from-run",
        type=Path,
        help="Reuse an existing run directory as the baseline instead of launching champion",
    )
    parser.add_argument(
        "--from-proposal",
        type=Path,
        help=(
            "Apply a saved meta proposal's auto_patch (with constraint repair) as the new "
            "champion config and launch it — use to resume after a crashed RSI restart"
        ),
    )
    parser.add_argument(
        "--propose-only",
        action="store_true",
        help="Score baseline + write auto_patch/suggestions; do not launch the trial campaign",
    )
    parser.add_argument("--model", default="qwen3-small", help="NRP model for meta proposer")
    parser.add_argument(
        "--diversity-factor",
        type=float,
        default=0.85,
        help="Trial diversity must be >= factor * baseline (default 0.85)",
    )
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument(
        "--refresh-seeds",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Refresh round.seeds_file from live elites before each campaign launch (default: true)",
    )
    parser.add_argument(
        "--harvest-archive",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Harvest run backtrack archives into global_backtrack_path before each launch (default: true)",
    )
    parser.add_argument(
        "--seed-score-floor",
        type=float,
        default=None,
        help=(
            "Live elite score floor for seed refresh "
            "(default: -11.0 docking, or analysis.elite_score_threshold for f2_qed_pen)"
        ),
    )
    parser.add_argument(
        "--interrupt-rsi",
        type=int,
        default=20,
        help="Pause campaign for meta when rounds_since_improvement >= N (default: 20; 0 disables)",
    )
    args = parser.parse_args(argv)

    if args.rounds < 1:
        parser.error("--rounds must be >= 1")
    if args.trials < 1:
        parser.error("--trials must be >= 1")
    if args.interrupt_rsi < 0:
        parser.error("--interrupt-rsi must be >= 0")
    if args.propose_only and args.trials != 1:
        # propose-only produces a single proposal from the baseline.
        args.trials = 1
    if args.from_proposal and args.from_run:
        parser.error("Use either --from-proposal or --from-run, not both")

    return run_meta_loop(
        config_path=args.config,
        rounds=args.rounds,
        trials=args.trials,
        env_file=args.env_file,
        from_run=args.from_run,
        from_proposal=args.from_proposal,
        propose_only=args.propose_only,
        verbose=args.verbose,
        model=args.model,
        diversity_factor=args.diversity_factor,
        refresh_seeds=args.refresh_seeds,
        harvest_archive=args.harvest_archive,
        seed_score_floor=args.seed_score_floor,
        interrupt_rsi=args.interrupt_rsi,
    )


if __name__ == "__main__":
    raise SystemExit(main())
