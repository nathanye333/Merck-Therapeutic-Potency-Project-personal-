"""Compact campaign diagnosis for the meta agent: window summaries, changes tried, trends."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence

DEFAULT_WINDOW_SIZE = 5


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _mean(values: Sequence[float]) -> float | None:
    nums = [float(v) for v in values if v is not None]
    if not nums:
        return None
    return sum(nums) / len(nums)


def _safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _primary_scores(metrics: Mapping[str, Any]) -> tuple[float | None, float | None, str]:
    """Campaign-primary this-round / in-run scores.

    For ``f2_qed_pen``, prefer ``best_objective_*`` (f = F2+10(1-QED)) over raw Vina
    so meta diagnosis / RSI windows match the optimization metric.
    """
    display = str(metrics.get("score_display") or "docking")
    raw_this = _safe_float(metrics.get("best_dock_this_round"))
    raw_run = _safe_float(metrics.get("best_dock_in_run"))
    if display == "f2_qed_pen":
        potency = metrics.get("potency") if isinstance(metrics.get("potency"), Mapping) else {}
        this_round = _safe_float(metrics.get("best_objective_this_round"))
        if this_round is None:
            this_round = _safe_float(potency.get("best_this_round"))
        in_run = _safe_float(metrics.get("best_objective_in_run"))
        return this_round if this_round is not None else raw_this, in_run if in_run is not None else raw_run, display
    return raw_this, raw_run, display


def _flatten_patch_keys(auto_patch: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(auto_patch, Mapping):
        return []
    keys: list[str] = []
    for section, block in auto_patch.items():
        if not isinstance(block, Mapping):
            keys.append(str(section))
            continue
        for key in block:
            keys.append(f"{section}.{key}")
    return keys


def summarize_changes_tried(prior_trials: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compact summary of prior meta trials: what moved, kept vs reverted."""
    rows: list[dict[str, Any]] = []
    kept_themes: list[str] = []
    reverted_themes: list[str] = []
    for trial in prior_trials:
        patch = trial.get("auto_patch") or {}
        keys = _flatten_patch_keys(patch if isinstance(patch, Mapping) else {})
        base = trial.get("baseline_score") or {}
        trial_score = trial.get("trial_score") or {}
        base_mean = _safe_float(base.get("top5pct_mean") if isinstance(base, Mapping) else None)
        trial_mean = _safe_float(
            trial_score.get("top5pct_mean") if isinstance(trial_score, Mapping) else None
        )
        delta = None
        if base_mean is not None and trial_mean is not None:
            # minimize: negative delta means better
            delta = trial_mean - base_mean
        kept = bool(trial.get("kept"))
        theme = ",".join(keys) if keys else "(empty)"
        if kept:
            kept_themes.append(theme)
        elif trial.get("skipped") != "empty_auto_patch" and not trial.get("propose_only"):
            reverted_themes.append(theme)
        rows.append({
            "trial_id": trial.get("trial_id"),
            "patch_keys": keys,
            "kept": kept,
            "propose_only": bool(trial.get("propose_only")),
            "skipped": trial.get("skipped"),
            "top5pct_delta": delta,
            "rationale": (trial.get("rationale") or "")[:160],
        })

    one_liner_parts: list[str] = []
    if kept_themes:
        one_liner_parts.append("kept: " + "; ".join(kept_themes[-5:]))
    if reverted_themes:
        one_liner_parts.append("reverted: " + "; ".join(reverted_themes[-5:]))
    if not one_liner_parts:
        one_liner_parts.append("no completed keep/revert trials yet")

    return {
        "n_trials": len(prior_trials),
        "one_liner": " | ".join(one_liner_parts),
        "trials": rows[-12:],
        "avoid_repeating": sorted(set(reverted_themes))[-8:],
    }


def _wave_parent_smiles(wave: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(wave, Mapping):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for row in wave.get("parents") or []:
        smi = ""
        if isinstance(row, str):
            smi = row.strip()
        elif isinstance(row, Mapping):
            smi = str(row.get("smiles") or "").strip()
        if not smi or smi in seen:
            continue
        seen.add(smi)
        out.append(smi)
    return out


def summarize_offline_wave_history(
    prior_trials: Sequence[Mapping[str, Any]] | None,
    *,
    lookback: int = 8,
    unproductive_limit: int = 2,
) -> dict[str, Any]:
    """Track recent offline_wave outcomes so meta stops spinning empty queues.

    A wave is unproductive when status is empty_queue / skipped_duplicate, or
    completed with zero promotions. After ``unproductive_limit`` consecutive
    unproductive waves, prefer_restart is true.
    """
    waves: list[dict[str, Any]] = []
    for trial in prior_trials or []:
        if str(trial.get("decision") or "") != "offline_wave":
            continue
        wr = trial.get("wave_result") if isinstance(trial.get("wave_result"), Mapping) else {}
        wave = trial.get("wave") if isinstance(trial.get("wave"), Mapping) else {}
        status = str(wr.get("status") or "") or None
        try:
            n_promoted = int(wr.get("n_promoted") or 0)
        except (TypeError, ValueError):
            n_promoted = 0
        parents = _wave_parent_smiles(wave)
        unproductive = status in {"empty_queue", "skipped_duplicate"} or (
            status == "completed" and n_promoted <= 0
        )
        waves.append({
            "trial_id": trial.get("trial_id"),
            "status": status,
            "n_promoted": n_promoted,
            "best_dock": wr.get("best_dock"),
            "parents": parents,
            "unproductive": unproductive,
        })

    recent = waves[-max(1, int(lookback)) :]
    consecutive = 0
    for row in reversed(recent):
        if row.get("unproductive"):
            consecutive += 1
        else:
            break

    avoid_parents: list[str] = []
    seen: set[str] = set()
    for row in recent:
        if not row.get("unproductive"):
            continue
        for smi in row.get("parents") or []:
            if smi in seen:
                continue
            seen.add(smi)
            avoid_parents.append(smi)

    return {
        "n_waves": len(waves),
        "recent": recent[-6:],
        "consecutive_unproductive": consecutive,
        "avoid_parents": avoid_parents[:24],
        "prefer_restart": consecutive >= max(1, int(unproductive_limit)),
        "unproductive_limit": int(unproductive_limit),
    }


def _round_snapshot(round_dir: Path, round_id: int) -> dict[str, Any]:
    """One round's compressed metrics + planner/critic tags."""
    metrics = _load_json(round_dir / "round_metrics.json") or {}
    traces = _load_json(round_dir / "agent_traces.json") or {}
    strategy = _load_json(round_dir / "strategy_decision.json") or traces.get("strategy") or {}
    analysis = _load_json(round_dir / "docking_analysis.json") or {}
    planner = traces.get("planner") or {}
    critic = traces.get("critic") or {}

    potency = metrics.get("potency") if isinstance(metrics.get("potency"), dict) else {}
    diversity = metrics.get("diversity") if isinstance(metrics.get("diversity"), dict) else {}
    novelty = metrics.get("novelty") if isinstance(metrics.get("novelty"), dict) else {}
    funnel = analysis.get("funnel") if isinstance(analysis.get("funnel"), dict) else {}
    per_mode = analysis.get("per_mode") if isinstance(analysis.get("per_mode"), dict) else {}

    mode_best: dict[str, Any] = {}
    for mode, block in per_mode.items():
        if isinstance(block, Mapping) and block.get("best_score") is not None:
            mode_best[str(mode)] = block.get("best_score")

    findings = []
    for finding in (critic.get("findings") or [])[:3]:
        if isinstance(finding, Mapping):
            text = (finding.get("text") or "")[:100]
            cat = finding.get("category")
            findings.append(f"{cat}:{text}" if cat else text)
        elif finding:
            findings.append(str(finding)[:100])

    next_steps = []
    for step in (critic.get("next_steps") or [])[:2]:
        if isinstance(step, Mapping):
            next_steps.append((step.get("text") or step.get("action") or "")[:80])
        elif step:
            next_steps.append(str(step)[:80])

    mix = planner.get("mix")
    if not isinstance(mix, dict):
        mix = None

    stance = None
    if isinstance(strategy, Mapping):
        stance = strategy.get("stance")

    primary_this, primary_run, score_display = _primary_scores(metrics)
    return {
        "round_id": round_id,
        "score_display": score_display,
        "best_dock_this_round": primary_this if primary_this is not None else potency.get("best_this_round"),
        "best_dock_in_run": primary_run,
        "best_raw_dock_this_round": metrics.get("best_dock_this_round"),
        "best_raw_dock_in_run": metrics.get("best_dock_in_run"),
        "rounds_since_improvement": potency.get("rounds_since_improvement"),
        "success_rate_of_docked": potency.get("success_rate_of_docked"),
        "n_scaffolds": diversity.get("n_scaffolds"),
        "internal_diversity": diversity.get("internal_diversity"),
        "fraction_novel_exact": novelty.get("fraction_novel_exact"),
        "mix": mix,
        "stance": stance,
        "planner_rationale": (planner.get("rationale_short") or "")[:120] or None,
        "critic_status": critic.get("status") if isinstance(critic, dict) else None,
        "critic_verdict": critic.get("evaluator_assessment") if isinstance(critic, dict) else None,
        "findings": findings,
        "next_steps": next_steps,
        "funnel": {
            "proposed": funnel.get("proposed"),
            "docked_ok": funnel.get("docked_ok"),
            "docked_failed": funnel.get("docked_failed"),
            "validity_rate": funnel.get("validity_rate"),
            "selection_rate_of_predicted": funnel.get("selection_rate_of_predicted"),
        } if funnel else None,
        "mode_best": mode_best or None,
    }


def _snapshot_from_history_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Fallback when round dirs are incomplete: use multi_round_report history row."""
    metrics = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
    traces = row.get("traces") if isinstance(row.get("traces"), Mapping) else {}
    potency = metrics.get("potency") if isinstance(metrics.get("potency"), Mapping) else {}
    diversity = metrics.get("diversity") if isinstance(metrics.get("diversity"), Mapping) else {}
    novelty = metrics.get("novelty") if isinstance(metrics.get("novelty"), Mapping) else {}
    planner = traces.get("planner") if isinstance(traces.get("planner"), Mapping) else {}
    strategy = traces.get("strategy") if isinstance(traces.get("strategy"), Mapping) else {}
    critic = traces.get("critic") if isinstance(traces.get("critic"), Mapping) else {}
    findings = []
    for finding in (critic.get("findings") or [])[:3]:
        if isinstance(finding, Mapping):
            text = (finding.get("text") or "")[:100]
            cat = finding.get("category")
            findings.append(f"{cat}:{text}" if cat else text)
        elif finding:
            findings.append(str(finding)[:100])
    next_steps = []
    for step in (critic.get("next_steps") or [])[:2]:
        if isinstance(step, Mapping):
            next_steps.append((step.get("text") or step.get("action") or "")[:80])
        elif step:
            next_steps.append(str(step)[:80])
    primary_this, primary_run, score_display = _primary_scores(metrics)
    return {
        "round_id": row.get("round_id"),
        "score_display": score_display,
        "best_dock_this_round": primary_this if primary_this is not None else potency.get("best_this_round"),
        "best_dock_in_run": primary_run,
        "best_raw_dock_this_round": metrics.get("best_dock_this_round"),
        "best_raw_dock_in_run": metrics.get("best_dock_in_run"),
        "rounds_since_improvement": potency.get("rounds_since_improvement"),
        "success_rate_of_docked": potency.get("success_rate_of_docked"),
        "n_scaffolds": diversity.get("n_scaffolds"),
        "internal_diversity": diversity.get("internal_diversity"),
        "fraction_novel_exact": novelty.get("fraction_novel_exact"),
        "mix": planner.get("mix") if isinstance(planner.get("mix"), dict) else None,
        "stance": strategy.get("stance"),
        "planner_rationale": (planner.get("rationale_short") or "")[:120] or None,
        "critic_status": critic.get("status"),
        "critic_verdict": critic.get("evaluator_assessment"),
        "findings": findings,
        "next_steps": next_steps,
        "funnel": None,
        "mode_best": None,
    }


def collect_round_snapshots(run_dir: Path | str) -> list[dict[str, Any]]:
    """Prefer per-round artifacts; fill gaps from multi_round_report history."""
    path = Path(run_dir)
    by_id: dict[int, dict[str, Any]] = {}

    report = _load_json(path / "multi_round_report.json") or {}
    for row in report.get("history") or []:
        if not isinstance(row, Mapping):
            continue
        rid = row.get("round_id")
        try:
            rid_i = int(rid)
        except (TypeError, ValueError):
            continue
        by_id[rid_i] = _snapshot_from_history_row(row)

    for round_dir in sorted(path.glob("round_*")):
        try:
            rid = int(round_dir.name.split("_", 1)[1])
        except (IndexError, ValueError):
            continue
        snap = _round_snapshot(round_dir, rid)
        # Prefer richer on-disk snapshot when metrics exist.
        if snap.get("best_dock_this_round") is not None or (round_dir / "round_metrics.json").is_file():
            prev = by_id.get(rid) or {}
            merged = dict(prev)
            for key, value in snap.items():
                if value is not None and value != [] and value != {}:
                    merged[key] = value
            # Keep history findings only if disk had none.
            if not merged.get("findings") and prev.get("findings"):
                merged["findings"] = prev["findings"]
            by_id[rid] = merged

    return [by_id[k] for k in sorted(by_id)]


def _summarize_window(snaps: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if not snaps:
        return {}
    round_ids = [s.get("round_id") for s in snaps if s.get("round_id") is not None]
    bests = [_safe_float(s.get("best_dock_this_round")) for s in snaps]
    bests_f = [b for b in bests if b is not None]
    run_bests = [_safe_float(s.get("best_dock_in_run")) for s in snaps]
    run_bests_f = [b for b in run_bests if b is not None]
    scaffolds = [_safe_float(s.get("n_scaffolds")) for s in snaps]
    idiv = [_safe_float(s.get("internal_diversity")) for s in snaps]
    success = [_safe_float(s.get("success_rate_of_docked")) for s in snaps]
    novel = [_safe_float(s.get("fraction_novel_exact")) for s in snaps]
    rsi = [_safe_float(s.get("rounds_since_improvement")) for s in snaps]

    stance_counts: Counter[str] = Counter()
    for snap in snaps:
        stance = snap.get("stance")
        if stance:
            stance_counts[str(stance)] += 1

    mix_sums = {"local": 0.0, "diverse": 0.0, "explore": 0.0}
    mix_n = 0
    for snap in snaps:
        mix = snap.get("mix")
        if not isinstance(mix, Mapping):
            continue
        mix_n += 1
        for key in mix_sums:
            val = _safe_float(mix.get(key))
            if val is not None:
                mix_sums[key] += val
    mix_avg = None
    if mix_n:
        mix_avg = {k: mix_sums[k] / mix_n for k in mix_sums}

    findings: list[str] = []
    seen: set[str] = set()
    for snap in snaps:
        for finding in snap.get("findings") or []:
            key = str(finding)
            if key in seen:
                continue
            seen.add(key)
            findings.append(key)
            if len(findings) >= 5:
                break
        if len(findings) >= 5:
            break

    rationales = [
        str(s.get("planner_rationale"))
        for s in snaps
        if s.get("planner_rationale")
    ]

    proposed = []
    docked = []
    for snap in snaps:
        funnel = snap.get("funnel")
        if isinstance(funnel, Mapping):
            p = _safe_float(funnel.get("proposed"))
            d = _safe_float(funnel.get("docked_ok"))
            if p is not None:
                proposed.append(p)
            if d is not None:
                docked.append(d)

    start = min(round_ids) if round_ids else None
    end = max(round_ids) if round_ids else None
    best_in_window = min(bests_f) if bests_f else None
    end_run_best = run_bests_f[-1] if run_bests_f else None
    start_run_best = run_bests_f[0] if run_bests_f else None
    delta_run_best = None
    if start_run_best is not None and end_run_best is not None:
        delta_run_best = end_run_best - start_run_best

    dominant_stance = stance_counts.most_common(1)[0][0] if stance_counts else None
    return {
        "rounds": f"{start}-{end}" if start is not None else None,
        "n_rounds": len(snaps),
        "best_dock_min": best_in_window,
        "best_dock_mean": _mean(bests_f) if bests_f else None,
        "run_best_start": start_run_best,
        "run_best_end": end_run_best,
        "delta_run_best": delta_run_best,
        "rounds_since_improvement_end": rsi[-1] if rsi and rsi[-1] is not None else None,
        "success_rate_mean": _mean([s for s in success if s is not None]),
        "n_scaffolds_mean": _mean([s for s in scaffolds if s is not None]),
        "internal_diversity_mean": _mean([s for s in idiv if s is not None]),
        "novel_exact_mean": _mean([s for s in novel if s is not None]),
        "mix_avg": mix_avg,
        "dominant_stance": dominant_stance,
        "stance_counts": dict(stance_counts),
        "findings": findings,
        "planner_rationale_sample": rationales[-1] if rationales else None,
        "funnel_mean": {
            "proposed": _mean(proposed),
            "docked_ok": _mean(docked),
        } if proposed or docked else None,
    }


def window_summaries(
    snapshots: Sequence[Mapping[str, Any]],
    *,
    window_size: int = DEFAULT_WINDOW_SIZE,
) -> list[dict[str, Any]]:
    """Bucket round snapshots into consecutive windows of ``window_size``."""
    if window_size < 1:
        raise ValueError("window_size must be >= 1")
    ordered = sorted(
        (s for s in snapshots if s.get("round_id") is not None),
        key=lambda s: int(s["round_id"]),  # type: ignore[arg-type]
    )
    if not ordered:
        return []
    # Group by floor((round_id-1)/window_size) so rounds 1-5, 6-10, ... stay aligned
    # even if history is a continuation mid-campaign.
    buckets: dict[int, list[Mapping[str, Any]]] = {}
    for snap in ordered:
        rid = int(snap["round_id"])  # type: ignore[arg-type]
        bucket = (rid - 1) // window_size
        buckets.setdefault(bucket, []).append(snap)
    return [_summarize_window(buckets[k]) for k in sorted(buckets)]


def build_symptoms(
    snapshots: Sequence[Mapping[str, Any]],
    campaign_score: Mapping[str, Any] | None = None,
    *,
    soft_threshold: float | None = None,
) -> list[str]:
    """Short end-of-campaign symptom tags for the meta agent."""
    symptoms: list[str] = []
    if not snapshots:
        symptoms.append("no_round_snapshots")
        return symptoms

    last = snapshots[-1]
    score_display = str(last.get("score_display") or "docking")
    for snap in reversed(snapshots):
        display = snap.get("score_display")
        if display:
            score_display = str(display)
            break

    rsi = _safe_float(last.get("rounds_since_improvement"))
    if rsi is not None and rsi >= 5:
        symptoms.append(f"plateau_{int(rsi)}_rounds")

    success = _safe_float(last.get("success_rate_of_docked"))
    if success is not None and success <= 0.0:
        symptoms.append("zero_success_rate")

    best = _safe_float(last.get("best_dock_in_run"))
    if best is None and campaign_score:
        best = _safe_float(campaign_score.get("best_dock"))
    # LE −15.5 gap is raw-Vina only; never fire it on f2_qed_pen (f-units).
    if score_display != "f2_qed_pen" and best is not None and -15.5 < best <= -15.0:
        symptoms.append("near_threshold_gap")
    # QED-pen: soft-threshold proximity in f-units (not LE offline-wave bait).
    if score_display == "f2_qed_pen" and best is not None and soft_threshold is not None:
        # Minimize: "near" means best is worse than soft but within 0.5 of it.
        if soft_threshold < best <= soft_threshold + 0.5:
            symptoms.append("near_soft_threshold_gap")
        if soft_threshold < best <= soft_threshold + 0.05:
            symptoms.append("near_soft_threshold_0_05")


    scaffolds = [_safe_float(s.get("n_scaffolds")) for s in snapshots[-5:]]
    scaffolds_f = [s for s in scaffolds if s is not None]
    if scaffolds_f and max(scaffolds_f) <= 2:
        symptoms.append("low_scaffold_diversity")

    stances = [str(s.get("stance")) for s in snapshots[-8:] if s.get("stance")]
    if stances and len(set(stances)) == 1:
        symptoms.append(f"stance_locked:{stances[-1]}")

    mix_local = []
    for snap in snapshots[-5:]:
        mix = snap.get("mix")
        if isinstance(mix, Mapping):
            total = sum(_safe_float(mix.get(k)) or 0.0 for k in ("local", "diverse", "explore"))
            local = _safe_float(mix.get("local")) or 0.0
            if total > 0:
                mix_local.append(local / total)
    if mix_local and _mean(mix_local) is not None and _mean(mix_local) >= 0.75:
        symptoms.append("local_mix_heavy")

    if campaign_score:
        div = campaign_score.get("diversity") if isinstance(campaign_score.get("diversity"), Mapping) else {}
        if _safe_float(campaign_score.get("top5pct_mean")) is None:
            symptoms.append("missing_top5pct_mean")
        if div and _safe_float(div.get("internal_diversity")) is not None:
            if float(div["internal_diversity"]) < 0.3:
                symptoms.append("low_internal_diversity")

    finding_tags = []
    for snap in snapshots[-10:]:
        for finding in snap.get("findings") or []:
            finding_tags.append(str(finding).split(":", 1)[0])
    if finding_tags:
        common = Counter(finding_tags).most_common(3)
        for tag, _n in common:
            symptoms.append(f"critic:{tag}")

    if not symptoms:
        symptoms.append("no_major_symptoms")
    return symptoms


def build_trends(
    windows: Sequence[Mapping[str, Any]],
    prior_trials: Sequence[Mapping[str, Any]],
    campaign_score: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Trajectory across windows + meta-trial champion score path."""
    window_best = [
        {"rounds": w.get("rounds"), "best_dock_min": w.get("best_dock_min"),
         "run_best_end": w.get("run_best_end"), "rsi_end": w.get("rounds_since_improvement_end"),
         "n_scaffolds_mean": w.get("n_scaffolds_mean")}
        for w in windows
    ]
    trial_path = []
    for trial in prior_trials:
        if trial.get("kept") and isinstance(trial.get("trial_score"), Mapping):
            mean = trial["trial_score"].get("top5pct_mean")
        elif isinstance(trial.get("baseline_score"), Mapping):
            mean = trial["baseline_score"].get("top5pct_mean")
        else:
            mean = None
        trial_path.append({
            "trial_id": trial.get("trial_id"),
            "kept": bool(trial.get("kept")),
            "top5pct_mean": mean,
        })
    return {
        "window_best_dock": window_best,
        "campaign_top5pct_mean": None if not campaign_score else campaign_score.get("top5pct_mean"),
        "campaign_best_dock": None if not campaign_score else campaign_score.get("best_dock"),
        "meta_trial_path": trial_path[-12:],
    }


def build_campaign_diagnosis(
    run_dir: Path | str,
    *,
    prior_trials: Sequence[Mapping[str, Any]] | None = None,
    campaign_score: Mapping[str, Any] | None = None,
    window_size: int = DEFAULT_WINDOW_SIZE,
    soft_threshold: float | None = None,
    champion_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Full meta context block: windows, symptoms, changes tried, trends."""
    snapshots = collect_round_snapshots(run_dir)
    windows = window_summaries(snapshots, window_size=window_size)
    trials = list(prior_trials or [])
    score = dict(campaign_score) if campaign_score else None
    if score is None:
        from meta_harness.score import campaign_score_from_run

        score = campaign_score_from_run(run_dir)
    threshold = soft_threshold
    if threshold is None and isinstance(champion_config, Mapping):
        planner = champion_config.get("planner")
        if isinstance(planner, Mapping):
            threshold = _safe_float(planner.get("soft_threshold"))
    score_display = "docking"
    for snap in reversed(snapshots):
        if snap.get("score_display"):
            score_display = str(snap["score_display"])
            break
    return {
        "window_size": window_size,
        "n_rounds_observed": len(snapshots),
        "score_display": score_display,
        "windows": windows,
        "symptoms": build_symptoms(snapshots, score, soft_threshold=threshold),
        "changes_tried": summarize_changes_tried(trials),
        "trends": build_trends(windows, trials, score),
    }
