"""NRP LLM call that proposes campaign config auto_patches + human suggestions."""



from __future__ import annotations



import json

from pathlib import Path

from typing import Any, Mapping, Sequence



from meta_harness.context import (
    build_campaign_diagnosis,
    summarize_offline_wave_history,
)

from meta_harness.offline_wave import (
    QED_PEN_RECIPES,
    RECIPE_NAMES,
    load_wave_parent_candidates,
    load_wave_parents_from_run,
    merge_wave_parent_pools,
)
from meta_harness.preflight import resolve_seeds_path

from meta_harness.patch import (

    AUTO_ANALYSIS_KEYS,

    AUTO_PLANNER_KEYS,

    AUTO_SELECTION_KEYS,

    META_DECISIONS,

    SUGGESTION_PATHS,

    extract_whitelisted_excerpt,

    parse_meta_response,

)

from molecular_designer.designer import DEFAULT_MODEL, call_nrp_json, load_nrp_client





def is_qed_pen_config(config: Mapping[str, Any] | None) -> bool:

    """True when the champion optimizes f = F2 + 10*(1-QED)."""

    if not isinstance(config, Mapping):

        return False

    metric = config.get("optimization_metric")

    if isinstance(metric, Mapping) and metric.get("kind") == "f2_qed_pen":

        return True

    planner = config.get("planner")

    if isinstance(planner, Mapping) and planner.get("display_score") == "f2_qed_pen":

        return True

    return False





def maybe_override_near_soft_stop(

    parsed: Mapping[str, Any],

    *,

    champion_config: Mapping[str, Any] | None,

    campaign_score: Mapping[str, Any] | None,

    mode: str,

    gap_max: float | None = None,

) -> dict[str, Any]:

    """If soft_threshold not yet met, force polish restart instead of stop.



    For f2_qed_pen minimize campaigns: any best_dock > soft_threshold means the

    soft goal is unmet. Override stop→restart on RSI and end-of-campaign so the

    meta loop keeps polishing until soft is hit (gap_max=None = no upper cap).

    Legacy near-miss behavior is gap_max=0.05.

    """

    out = dict(parsed)

    if mode not in {"rsi_interrupt", "end_of_campaign"} or out.get("decision") != "stop":

        return out

    if not is_qed_pen_config(champion_config):

        return out

    soft = None

    planner = (

        champion_config.get("planner") if isinstance(champion_config, Mapping) else None

    )

    if isinstance(planner, Mapping):

        soft = planner.get("soft_threshold")

    best = None

    if isinstance(campaign_score, Mapping):

        best = campaign_score.get("best_dock")

    try:

        soft_f = float(soft) if soft is not None else None

        best_f = float(best) if best is not None else None

    except (TypeError, ValueError):

        return out

    if soft_f is None or best_f is None:

        return out

    gap = best_f - soft_f

    if gap <= 0.0:

        return out

    if gap_max is not None and gap > float(gap_max):

        return out

    out["decision"] = "restart"

    out["rationale"] = (

        f"Override stop→restart: best f={best_f:.4f} still above "

        f"soft_threshold={soft_f:.4f} (gap={gap:.4f}); keep polishing. "

        + str(out.get("rationale") or "")

    )

    patch = out.get("auto_patch") if isinstance(out.get("auto_patch"), dict) else {}

    planner_patch = dict(patch.get("planner") or {})

    selection_patch = dict(patch.get("selection") or {})

    planner_patch.setdefault("max_locals_on_leader_scaffold", 8)

    planner_patch.setdefault("high_qed_leader_dock_slots", 8)

    planner_patch.setdefault("niche_local_patience", 8)

    planner_patch.setdefault("crossover_n", 24)

    selection_patch.setdefault("mode_allocation", {"local": 0.85, "explore": 0.15})

    out["auto_patch"] = {

        **patch,

        "planner": planner_patch,

        "selection": selection_patch,

    }

    out["stop_override"] = (

        "near_soft_threshold_0_05" if gap_max == 0.05 else "soft_not_met"

    )

    return out



def _parent_smiles_from_wave(wave: Mapping[str, Any] | None) -> list[str]:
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


def maybe_override_stale_offline_wave(
    parsed: Mapping[str, Any],
    *,
    prior_trials: Sequence[Mapping[str, Any]] | None,
    mode: str,
    unproductive_limit: int = 2,
) -> dict[str, Any]:
    """Block repeated empty-queue / zero-promote offline_wave loops.

    After enough consecutive unproductive waves, force restart with an explore
    nudge. Also force restart when proposed parents mostly repeat avoid_parents.
    """
    out = dict(parsed)
    if mode not in {"rsi_interrupt", "end_of_campaign"}:
        return out
    if out.get("decision") != "offline_wave":
        return out

    hist = summarize_offline_wave_history(
        prior_trials,
        unproductive_limit=unproductive_limit,
    )
    proposed = _parent_smiles_from_wave(
        out.get("wave") if isinstance(out.get("wave"), Mapping) else None
    )
    avoid = set(hist.get("avoid_parents") or [])
    overlap = [s for s in proposed if s in avoid]
    overlap_frac = (len(overlap) / len(proposed)) if proposed else 0.0
    stale_parents = bool(proposed) and overlap_frac >= 0.5
    if not hist.get("prefer_restart") and not stale_parents:
        return out

    reason = (
        f"Override offline_wave→restart: {hist.get('consecutive_unproductive', 0)} "
        f"consecutive unproductive waves (empty_queue / 0 promoted)."
        if hist.get("prefer_restart")
        else (
            f"Override offline_wave→restart: {len(overlap)}/{len(proposed)} "
            "proposed parents already failed in recent unproductive waves."
        )
    )
    out["decision"] = "restart"
    out["wave"] = None
    out["rationale"] = reason + " " + str(out.get("rationale") or "")
    patch = out.get("auto_patch") if isinstance(out.get("auto_patch"), dict) else {}
    planner_patch = dict(patch.get("planner") or {})
    selection_patch = dict(patch.get("selection") or {})
    # Push away from mined local SAR basin toward fresh chemotypes.
    planner_patch.setdefault("crossover_n", 64)
    planner_patch.setdefault("enum_edits_n", 64)
    planner_patch.setdefault("high_qed_leader_dock_slots", 12)
    planner_patch.setdefault("max_locals_on_leader_scaffold", 6)
    selection_patch.setdefault(
        "mode_allocation",
        {"local": 0.35, "explore": 0.45, "diverse": 0.20},
    )
    out["auto_patch"] = {
        **patch,
        "planner": planner_patch,
        "selection": selection_patch,
    }
    out["offline_wave_override"] = {
        "reason": "stale_or_empty_queue_loop",
        "consecutive_unproductive": hist.get("consecutive_unproductive"),
        "parent_overlap": len(overlap),
        "parent_n": len(proposed),
    }
    return out



META_SYSTEM_PROMPT = """You are a meta-optimizer for an F2 thrombin docking campaign harness.



You receive:

- champion config excerpt (whitelisted numeric knobs + objective text + optimization_metric)

- campaign score (primary: top5pct_mean; minimize → more negative is better)

- diagnosis: every-N-round window summaries, symptom tags, changes already tried, trends

- optional interrupt context (RSI pause mid-campaign)

- prior trial outcomes

- available offline_wave recipes (named chemistry operators; you only pick a recipe + dock budget)



Score units follow optimization_metric:

- kind=docking (default): scores are raw Vina F2 kcal/mol.

- kind=f2_qed_pen: scores / soft_threshold / elites are f = F2 + 10*(1-QED) (not raw F2).

  Optimize BOTH docking and QED via f; do not propose patches that chase raw F2 by killing QED.

  Soft target is typically f≤−12.5. Use qed_pen_local_sar offline_wave (NOT LE HA36 recipes) when plateaued near soft_threshold on a strong lineage; use decision=escape (optional qed_pen_scaffold_escape wave) to force scaffold hops even in Phase B. Meta must pick parents from wave_parent_candidates.



Use diagnosis before proposing:

- Cite which windows / symptoms motivate the change.

- Do NOT repeat patch themes listed under changes_tried.avoid_repeating unless a new rationale is clear.

- Prefer small, attributable changes (one theme per trial).

- When kind=docking and best_dock is near −15.5 (about −15.0 to −15.4) with zero_success_rate, prefer decision=offline_wave over knob restarts.

- When kind=f2_qed_pen and near soft_threshold / plateaued on a productive lineage, prefer decision=offline_wave with recipe=qed_pen_local_sar and wave.parents chosen from wave_parent_candidates unless offline_wave_history.prefer_restart is true (then restart with novel chemotype knobs).

- When kind=f2_qed_pen and RSI high / lineage monopoly / need a chemotype hop (Phase A or B), prefer decision=escape with planner.force_escape_rounds (default 5) and optional wave.recipe=qed_pen_scaffold_escape using distant parents (not leader Murcko).



Respond with JSON only (no markdown fences) matching:

{

  "decision": "resume|restart|stop|offline_wave|escape",

  "rationale": "<short why; reference symptoms/windows>",

  "auto_patch": {

    "selection": { ... only whitelisted numeric keys ... },

    "planner": { ... only whitelisted numeric tool/budget knobs ... },

    "analysis": { ... only whitelisted numeric keys ... }

  },

  "wave": {

    "recipe": "<one of allowed recipes>",

    "dock_budget": <int 1..256>,

    "max_depth": <optional int 1..4>,

    "workers": <optional int 1..16>,

    "promote_threshold": <optional float; LE default -15.2; qed_pen default -12.0>,

    "parents": ["<SMILES from wave_parent_candidates>", "..."],

    "score_metric": "docking|f2_qed_pen"

  },

  "suggestions": [

    { "path": "planner.objective_prompt", "proposed": "<full new prompt text>", "why": "<short>" }

  ]

}



Decision meanings:

- resume: continue the SAME run_id from the next round (no auto_patch applied; use when soft recovery is enough or interrupt was premature).

- restart: apply auto_patch, refresh seeds/archive, start a NEW run_id.

- offline_wave: run a named pose-guided enum wave; auto_patch MUST be {}; wave is required. For LE gaps use ha37/cl/open_ring recipes; for f2_qed_pen use qed_pen_local_sar and set wave.parents from wave_parent_candidates. Promoted hits refresh seeds; campaign then resumes/restarts without inventing chemistry.

- escape: force scaffold-escape live dock budget for N rounds (planner.force_escape_rounds, default 5) even in Phase B; optional wave.recipe=qed_pen_scaffold_escape first. auto_patch should be planner-only (escape knobs). Then restart/resume with the force applied.

- stop: end the meta series (no further campaigns).



Rules:

- On RSI interrupt, choose resume vs restart vs offline_wave vs escape deliberately; default to restart only if config knobs clearly need changing.

- auto_patch may only use numeric / allocation knobs from the whitelist provided in the user message.

- Never put objective_prompt or objective inside auto_patch — those belong in suggestions only.

- suggestions paths must be exactly planner.objective_prompt or planner.objective.

- selection.weights and mode_allocation values should be non-negative; they will be renormalized.

- HARD: planner.n_workers * planner.n_per_worker must be <= round.max_proposals (see champion_excerpt.round_constraints). Prefer raising n_per_worker only when product still fits.

- If decision is resume, stop, or offline_wave, auto_patch must be {}.

- wave is allowed for decision=offline_wave (required) or decision=escape (optional); omit wave otherwise.

- wave.recipe must be one of the allowed offline_wave recipes in the user payload. Do NOT invent SMARTS or edit operators.

- For qed_pen_local_sar / qed_pen_scaffold_escape, wave.parents is REQUIRED and must be SMILES copied from wave_parent_candidates (typically 2–6). Prefer distant / non-leader parents for scaffold_escape.

- If offline_wave_history.prefer_restart is true, or consecutive_unproductive >= 2, do NOT choose offline_wave — choose restart with a small novel-chemotype auto_patch.

- Never reuse SMILES listed in offline_wave_history.avoid_parents for wave.parents.

- If no prompt change is warranted, return suggestions as [].

- If validation_error is present, fix that exact failure in the next auto_patch/wave (or choose resume).

"""





def _wave_parents_from_run_only(champion_config: Mapping[str, Any]) -> bool:
    """Ablation / fresh-series isolation: never pull MolOpt live-focus elites."""
    for key in ("meta_harness", "meta", "campaign"):
        block = champion_config.get(key)
        if isinstance(block, Mapping) and block.get("wave_parents_from_run_only"):
            return True
    planner = champion_config.get("planner") if isinstance(champion_config.get("planner"), Mapping) else {}
    if isinstance(planner, Mapping) and planner.get("wave_parents_from_run_only"):
        return True
    round_block = champion_config.get("round") if isinstance(champion_config.get("round"), Mapping) else {}
    run_id = str((round_block or {}).get("run_id") or "").lower()
    if "ablation" in run_id or "nomolopt" in run_id or "no_molopt" in run_id:
        return True
    prompt = str((planner or {}).get("objective_prompt") or "").lower()
    compact = prompt.replace(" ", "")
    if "no-molopt" in prompt or "nomolopt" in compact or "no_molopt" in compact:
        return True
    return False


def _resolve_wave_parent_candidates(
    champion_config: Mapping[str, Any],
    *,
    run_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    max_n: int = 12,
) -> list[dict[str, Any]]:
    """Load elite SMILES the meta LLM may pick as offline SAR parents.

    Priority:
    1. In-run docks/elites from ``run_dir`` (always preferred when present)
    2. Config ``round.seeds_file`` via ``config_path``
    3. Optional legacy fallback to named seeds — **skipped** when ablation isolation
       is on (``wave_parents_from_run_only`` / ablation run id)
    """
    isolated = _wave_parents_from_run_only(champion_config)
    run_parents = load_wave_parents_from_run(run_dir, max_n=max_n * 2)

    seeds_path = None
    if config_path is not None:
        seeds_path = resolve_seeds_path(champion_config, Path(config_path))
    if seeds_path is None:
        # Prefer analysis.seed_scores_file / round.seeds_file without live-focus default.
        analysis = champion_config.get("analysis") if isinstance(champion_config.get("analysis"), Mapping) else {}
        round_block = champion_config.get("round") if isinstance(champion_config.get("round"), Mapping) else {}
        name = None
        if isinstance(round_block, Mapping):
            name = round_block.get("seeds_file")
        if not name and isinstance(analysis, Mapping):
            name = analysis.get("seed_scores_file")
        if name:
            repo_configs = Path(__file__).resolve().parents[2] / "configs"
            cand = repo_configs / str(Path(str(name)).name)
            if cand.is_file():
                seeds_path = cand
        elif not isolated:
            # Legacy non-ablation fallback only.
            repo_configs = Path(__file__).resolve().parents[2] / "configs"
            cand = repo_configs / "seeds-f2-qed-pen-live-focus.json"
            if cand.is_file():
                seeds_path = cand

    seed_parents = load_wave_parent_candidates(seeds_path, max_n=max_n * 2)
    if isolated:
        # Ablation: only this run's docks + configured seeds that are not live gifts.
        clean_seeds = [
            p for p in seed_parents
            if str(p.get("score_source") or "") in {"", "dockstring_dataset", "seeds", "None"}
            or str(p.get("score_source") or "").startswith("dockstring")
        ]
        # If score_source filtering emptied the list, keep seeds but still no live-focus file.
        seed_pool = clean_seeds or seed_parents
        return merge_wave_parent_pools(run_parents, seed_pool, max_n=max_n)
    # Normal: seeds first (often stronger known elites), then fill from the live run.
    return merge_wave_parent_pools(seed_parents, run_parents, max_n=max_n)




def build_meta_user_message(

    *,

    champion_config: Mapping[str, Any],

    campaign_score: Mapping[str, Any],

    prior_trials: Sequence[Mapping[str, Any]] | None = None,

    history_summary: Sequence[Mapping[str, Any]] | None = None,

    diagnosis: Mapping[str, Any] | None = None,

    interrupt: Mapping[str, Any] | None = None,

    mode: str = "end_of_campaign",

    validation_error: str | None = None,

    wave_parent_candidates: Sequence[Mapping[str, Any]] | None = None,

) -> str:

    excerpt = extract_whitelisted_excerpt(champion_config)

    qed_pen = is_qed_pen_config(champion_config)

    allowed = sorted(META_DECISIONS)

    if qed_pen:

        recipes = sorted(QED_PEN_RECIPES)

        recipe_notes = {

            "qed_pen_local_sar": (

                "Local SAR on meta-selected parents: grow_me / grow_f / aza / halogen_swap / "

                "f_migrate under QED-pen size limits. score_metric=f2_qed_pen "

                "(promote on f = F2+10*(1-QED), default promote_threshold −12.0). "

                "REQUIRED: wave.parents = 2–6 SMILES from wave_parent_candidates. "

                "LE HA36 recipes are unavailable."

            ),

            "qed_pen_scaffold_escape": (

                "Scaffold-escape wave on distant parents (not leader Murcko local SAR): "

                "aza / halogen_swap / f_migrate / grow_f / brics; ban grow_me. "

                "score_metric=f2_qed_pen. REQUIRED: wave.parents from wave_parent_candidates "

                "tagged distant/escape (never tag=leader/local/exploit). "

                "Prefer decision=escape which also forces live escape dock budget."

            ),

        }

    else:

        recipes = sorted(RECIPE_NAMES - QED_PEN_RECIPES)

        recipe_notes = {

            "ha37_contract": (

                "Coded HA37→HA36: nobridge CH2 delete + diene contract + shrink, "

                "keeping Me and all F (demethyl/F-strip rejected). No grow-Me. "

                "Promote default −15.2. Identical queues are skipped."

            ),

            "cl_pyridazine_net_ha0": "Net-HA0 aza / F-migrate / halogen / BRICS×HA37 on −15.3 Cl tip; ban Me-add.",

            "open_ring_tighten": "Local edits on open-ring −15.2; ban reclose to HA37.",

            "all_gaps": "Run all three recipes' expansions into one dock queue.",

        }

    payload: dict[str, Any] = {

        "mode": mode,

        "allowed_decisions": allowed,

        "whitelist": {

            "selection": sorted(AUTO_SELECTION_KEYS),

            "planner": sorted(AUTO_PLANNER_KEYS),

            "analysis": sorted(AUTO_ANALYSIS_KEYS),

            "suggestion_paths": sorted(SUGGESTION_PATHS),

        },

        "offline_wave_recipes": recipes,

        "offline_wave_notes": recipe_notes,

        "champion_excerpt": excerpt,

        "campaign_score": dict(campaign_score),

        "diagnosis": dict(diagnosis) if diagnosis else None,

        "interrupt": dict(interrupt) if interrupt else None,

        "prior_trials": list(prior_trials or [])[-10:],

        "primary_metric": "top5pct_mean (minimize; f-units when f2_qed_pen)",

        "diversity_gate": "trial must keep n_scaffolds and internal_diversity >= 0.85 * baseline",

        "score_units_note": (

            "f = F2 + 10*(1-QED) when optimization_metric.kind=f2_qed_pen; else raw Vina F2. "

            "Diagnosis best_dock_* fields already use the campaign primary metric."

        ),

    }


    wave_hist = summarize_offline_wave_history(prior_trials)
    payload["offline_wave_history"] = wave_hist
    if wave_hist.get("prefer_restart"):
        payload["offline_wave_block"] = (
            "HARD: consecutive unproductive offline waves detected. "
            "Do NOT choose offline_wave; choose restart with novel chemotype knobs."
        )

    if wave_parent_candidates:

        avoid = set(wave_hist.get("avoid_parents") or [])
        fresh = [c for c in list(wave_parent_candidates) if str((c or {}).get("smiles") or "") not in avoid]
        stale = [c for c in list(wave_parent_candidates) if str((c or {}).get("smiles") or "") in avoid]
        ranked = (fresh + stale)[:12]
        payload["wave_parent_candidates"] = ranked
        payload["wave_parent_pick_rule"] = (
            "Copy SMILES verbatim into wave.parents for qed_pen_local_sar. "
            "Prefer 2–6 diverse elites near the soft_threshold frontier. "
            "Do NOT pick SMILES in offline_wave_history.avoid_parents "
            "(already mined / empty-queue)."
        )

    if validation_error:

        payload["validation_error"] = validation_error

        payload["guidance_override"] = (

            "Previous proposal failed validation. Propose a corrected "

            "auto_patch/wave that avoids this error, or decision=resume."

        )

    if qed_pen:
        isolated = _wave_parents_from_run_only(champion_config)
        if isolated:
            payload["ablation_isolation"] = True
            payload["wave_parent_pick_rule"] = (
                "ABLATION / fresh-run isolation: wave.parents MUST be copied from "
                "wave_parent_candidates only (this run's docks + dockstring-only seeds). "
                "Never invent or recall MolOpt / live-focus SMILES. "
                "If candidates are all weak (far from soft_threshold), prefer "
                "decision=escape (optional qed_pen_scaffold_escape) or restart — "
                "do NOT offline_wave grind external gifted chemotypes."
            )
            if mode == "rsi_interrupt":
                payload["guidance"] = (
                    "ABLATION no-MolOpt RSI pause. wave_parent_candidates are "
                    "run-local + configured seeds only. If best_dock is far from "
                    "soft_threshold (e.g. worse than -11), prefer decision=escape "
                    "with qed_pen_scaffold_escape / force_escape_rounds, or restart "
                    "with explore knobs — NOT qed_pen_local_sar on gifted elites. "
                    "offline_wave local_sar only when parents from THIS list are "
                    "near the soft bar. Do NOT stop while worse than soft_threshold."
                )
            else:
                payload["guidance"] = (
                    "ABLATION no-MolOpt trial. Keep series isolated from MolOpt gifts. "
                    "Prefer escape/restart for chemotype hops; local_sar only on "
                    "wave_parent_candidates from this run/seeds."
                )
        elif mode == "rsi_interrupt":
            payload["guidance"] = (
                "Campaign paused for RSI on f2_qed_pen (f-units). Prefer offline_wave "
                "(qed_pen_local_sar + fresh parents) when plateaued near soft_threshold, "
                "unless offline_wave_history.prefer_restart — then restart with novel "
                "chemotype knobs (explore/crossover/enum). Avoid avoid_parents. "
                "Do NOT stop while best_dock is still worse than soft_threshold. "
                "LE HA36 recipes are unavailable."
            )
        else:
            payload["guidance"] = (
                "End-of-campaign / next-trial on f2_qed_pen. Prefer offline_wave "
                "(qed_pen_local_sar; fresh parents only) when near soft_threshold / plateaued, "
                "unless offline_wave_history.prefer_restart — then restart with novel chemotype "
                "knobs. Do NOT stop while best_dock is still worse than soft_threshold."
            )



    elif mode == "rsi_interrupt":

        payload["guidance"] = (

            "Campaign paused for RSI. Choose resume (same run), restart (new run + auto_patch), "

            "offline_wave (named gap wave + seed promote), or stop."

        )

    else:

        payload["guidance"] = (

            "End-of-campaign / next-trial proposal. Prefer offline_wave when near −15.5 with a known "

            "gap, else restart with a small auto_patch, or stop if further trials are not warranted. "

            "resume is unusual here."

        )

    # Raw per-round history is optional fallback when diagnosis windows are absent.

    if not diagnosis or not (diagnosis.get("windows")):

        payload["round_trend"] = list(history_summary or [])[-20:]

    return (

        "Propose the next campaign decision and config change.\n\n"

        + json.dumps(payload, indent=2, default=str)

    )





def propose_meta_patch(

    *,

    champion_config: Mapping[str, Any],

    campaign_score: Mapping[str, Any],

    prior_trials: Sequence[Mapping[str, Any]] | None = None,

    history_summary: Sequence[Mapping[str, Any]] | None = None,

    diagnosis: Mapping[str, Any] | None = None,

    interrupt: Mapping[str, Any] | None = None,

    mode: str = "end_of_campaign",

    run_dir: Path | str | None = None,

    config_path: Path | str | None = None,

    window_size: int = 5,

    env_file: Path | None = None,

    model: str = DEFAULT_MODEL,

    client: Any | None = None,

    temperature: float = 0.4,

    enable_thinking: bool = False,

    validation_error: str | None = None,

) -> dict[str, Any]:

    """Call NRP and return parsed patch plus full call trace fields."""

    diag = dict(diagnosis) if diagnosis else None

    if diag is None and run_dir is not None:

        diag = build_campaign_diagnosis(

            run_dir,

            prior_trials=prior_trials,

            campaign_score=campaign_score,

            window_size=window_size,

            champion_config=champion_config,

        )

    default_decision = "resume" if mode == "rsi_interrupt" else "restart"

    qed_pen = is_qed_pen_config(champion_config)

    llm = client or load_nrp_client(env_file)

    messages = [

        {"role": "system", "content": META_SYSTEM_PROMPT},

        {

            "role": "user",

            "content": build_meta_user_message(

                champion_config=champion_config,

                campaign_score=campaign_score,

                prior_trials=prior_trials,

                history_summary=history_summary,

                diagnosis=diag,

                interrupt=interrupt,

                mode=mode,

                validation_error=validation_error,

                wave_parent_candidates=_resolve_wave_parent_candidates(
                    champion_config,
                    run_dir=run_dir,
                    config_path=config_path,
                ) if qed_pen else None,

            ),

        },

    ]

    result = call_nrp_json(

        llm,

        model,

        messages,

        temperature=temperature,

        enable_thinking=enable_thinking,

    )

    parsed = parse_meta_response(result.text, default_decision=default_decision)

    if qed_pen and parsed.get("decision") == "offline_wave":

        wave = parsed.get("wave") if isinstance(parsed.get("wave"), dict) else {}

        recipe = str(wave.get("recipe") or "")

        if recipe not in QED_PEN_RECIPES:

            raise ValueError(

                "f2_qed_pen offline_wave must use recipe=qed_pen_local_sar "

                f"(got {recipe!r}); LE recipes are unavailable"

            )

        parents = wave.get("parents") or wave.get("parents_file")

        if not parents:

            raise ValueError(

                "qed_pen_local_sar requires wave.parents selected from "

                "wave_parent_candidates (or parents_file)"

            )

    parsed = maybe_override_near_soft_stop(

        parsed,

        champion_config=champion_config,

        campaign_score=campaign_score,

        mode=mode,

    )

    parsed = maybe_override_stale_offline_wave(

        parsed,

        prior_trials=prior_trials,

        mode=mode,

    )

    parsed["raw_text"] = result.text

    parsed["model"] = result.model

    parsed["messages"] = messages

    parsed["diagnosis"] = diag

    parsed["mode"] = mode

    parsed["call"] = {

        "temperature": temperature,

        "enable_thinking": enable_thinking,

        "model": model,

    }

    parsed["usage"] = {

        "prompt_tokens": result.prompt_tokens,

        "completion_tokens": result.completion_tokens,

        "total_tokens": result.total_tokens,

    }

    return parsed

