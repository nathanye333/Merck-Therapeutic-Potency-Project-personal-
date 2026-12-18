"""Seed refresh + global backtrack harvest before launching meta campaigns."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping

_ROOT = Path(__file__).resolve().parents[2]


def rebase_rel_path(value: str, *, src_dir: Path, dest_dir: Path) -> str:
    """Rewrite a config-relative path so it still resolves after the JSON moves."""
    path = Path(value).expanduser()
    if path.is_absolute():
        return value
    abs_path = (src_dir / path).resolve()
    return str(Path(os.path.relpath(abs_path, dest_dir)))


def rebase_config_paths(
    config: dict[str, Any],
    *,
    src_dir: Path,
    dest_dir: Path,
) -> dict[str, Any]:
    """Adjust known relative file fields when writing a config into another directory."""
    if src_dir.resolve() == dest_dir.resolve():
        return config

    def rebase(block: dict[str, Any] | None, key: str) -> None:
        if not isinstance(block, dict):
            return
        raw = block.get(key)
        if isinstance(raw, str) and raw.strip():
            block[key] = rebase_rel_path(raw, src_dir=src_dir, dest_dir=dest_dir)

    def rebase_list(block: dict[str, Any] | None, key: str) -> None:
        if not isinstance(block, dict):
            return
        raw = block.get(key)
        if not isinstance(raw, list):
            return
        block[key] = [
            rebase_rel_path(item, src_dir=src_dir, dest_dir=dest_dir)
            if isinstance(item, str) and item.strip()
            else item
            for item in raw
        ]

    rebase(config.get("round") if isinstance(config.get("round"), dict) else None, "seeds_file")
    rebase(config, "output_root")
    rebase(config, "proposals_file")
    rebase(config, "model_dir")
    scoring = config.get("scoring") if isinstance(config.get("scoring"), dict) else None
    rebase(scoring, "model_path")
    rebase(scoring, "metadata_path")
    potency = config.get("potency") if isinstance(config.get("potency"), dict) else None
    rebase(potency, "model_dir")
    analysis = config.get("analysis") if isinstance(config.get("analysis"), dict) else None
    rebase(analysis, "seed_scores_file")
    planner = config.get("planner") if isinstance(config.get("planner"), dict) else None
    rebase(planner, "global_backtrack_path")
    dataset = config.get("dockstring_dataset") if isinstance(config.get("dockstring_dataset"), dict) else None
    rebase(dataset, "path")
    rebase(dataset, "cluster_split_path")
    rebase(dataset, "basin_index_path")
    evaluation = config.get("evaluation") if isinstance(config.get("evaluation"), dict) else None
    context = evaluation.get("context") if isinstance(evaluation, dict) else None
    if isinstance(context, dict):
        rebase(context, "dataset_dir")
        rebase(context, "assay_snapshot_dir")
        rebase_list(context, "documents")
    return config


def missing_rebased_paths(
    config: Mapping[str, Any],
    config_dir: Path,
) -> list[str]:
    """Return relative path fields that do not resolve to an existing file/dir."""
    missing: list[str] = []

    def check(label: str, raw: Any) -> None:
        if not isinstance(raw, str) or not raw.strip():
            return
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = (config_dir / path).resolve()
        if not path.exists():
            missing.append(f"{label}={raw} → {path}")

    round_block = config.get("round") if isinstance(config.get("round"), Mapping) else {}
    check("round.seeds_file", round_block.get("seeds_file") if isinstance(round_block, Mapping) else None)
    check("output_root", config.get("output_root"))
    scoring = config.get("scoring") if isinstance(config.get("scoring"), Mapping) else {}
    if isinstance(scoring, Mapping):
        check("scoring.model_path", scoring.get("model_path"))
        check("scoring.metadata_path", scoring.get("metadata_path"))
    potency = config.get("potency") if isinstance(config.get("potency"), Mapping) else {}
    if isinstance(potency, Mapping):
        check("potency.model_dir", potency.get("model_dir"))
    analysis = config.get("analysis") if isinstance(config.get("analysis"), Mapping) else {}
    if isinstance(analysis, Mapping):
        check("analysis.seed_scores_file", analysis.get("seed_scores_file"))
    planner = config.get("planner") if isinstance(config.get("planner"), Mapping) else {}
    if isinstance(planner, Mapping):
        check("planner.global_backtrack_path", planner.get("global_backtrack_path"))
    dataset = config.get("dockstring_dataset") if isinstance(config.get("dockstring_dataset"), Mapping) else {}
    if isinstance(dataset, Mapping):
        check("dockstring_dataset.path", dataset.get("path"))
        check("dockstring_dataset.cluster_split_path", dataset.get("cluster_split_path"))
        check("dockstring_dataset.basin_index_path", dataset.get("basin_index_path"))
    evaluation = config.get("evaluation") if isinstance(config.get("evaluation"), Mapping) else {}
    context = evaluation.get("context") if isinstance(evaluation, Mapping) else {}
    if isinstance(context, Mapping):
        check("evaluation.context.dataset_dir", context.get("dataset_dir"))
        check("evaluation.context.assay_snapshot_dir", context.get("assay_snapshot_dir"))
        docs = context.get("documents")
        if isinstance(docs, list):
            for i, doc in enumerate(docs):
                check(f"evaluation.context.documents[{i}]", doc)
    return missing


def _load_script(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # Ensure repo roots are importable the same way the scripts expect.
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    if str(_ROOT / "src") not in sys.path:
        sys.path.insert(0, str(_ROOT / "src"))
    spec.loader.exec_module(module)
    return module


def resolve_seeds_path(config: Mapping[str, Any], config_path: Path) -> Path | None:
    """Resolve ``round.seeds_file`` relative to the config directory."""
    round_block = config.get("round") if isinstance(config.get("round"), Mapping) else {}
    seeds_file = round_block.get("seeds_file") if isinstance(round_block, Mapping) else None
    if not seeds_file:
        return None
    path = Path(str(seeds_file))
    if not path.is_absolute():
        path = (config_path.parent / path).resolve()
    return path


def resolve_archive_path(config: Mapping[str, Any], config_path: Path) -> Path:
    """Resolve harvest output from ``planner.global_backtrack_path`` or default."""
    planner = config.get("planner") if isinstance(config.get("planner"), Mapping) else {}
    raw = planner.get("global_backtrack_path") if isinstance(planner, Mapping) else None
    if raw:
        path = Path(str(raw))
        if not path.is_absolute():
            path = (config_path.parent / path).resolve()
        return path
    from strategy_planner.backtrack_archive import default_global_backtrack_path

    return default_global_backtrack_path(_ROOT)


def _limits_from_config(config: Mapping[str, Any]) -> dict[str, float | int]:
    limits = config.get("limits") if isinstance(config.get("limits"), Mapping) else {}
    return {
        "min_mw": float(limits.get("min_mw", 200.0)),
        "max_mw": float(limits.get("max_mw", 500.0)),
        "max_heavy": int(limits.get("max_heavy_atoms", 36)),
        "max_rot": int(limits.get("max_rotatable_bonds", 8)),
    }


def campaign_run_id_prefix(config: Mapping[str, Any]) -> str:
    """Directory prefix for live-run harvest (keeps LE / QED-pen series separate)."""
    import re

    metric = config.get("optimization_metric") if isinstance(config.get("optimization_metric"), Mapping) else {}
    if isinstance(metric, Mapping) and metric.get("kind") == "f2_qed_pen":
        return "team_f2_qed_pen"
    round_block = config.get("round") if isinstance(config.get("round"), Mapping) else {}
    run_id = str((round_block or {}).get("run_id") or "team_f2").strip()
    # Drop trailing _vN / _vN_hex so team_f2_le155_focus153_v2 matches family runs.
    run_id = re.sub(r"_v\d+$", "", run_id)
    return run_id or "team_f2"


def _metric_argv(config: Mapping[str, Any]) -> list[str]:
    metric = config.get("optimization_metric") if isinstance(config.get("optimization_metric"), Mapping) else {}
    kind = "docking"
    weight = 10.0
    if isinstance(metric, Mapping):
        if isinstance(metric.get("kind"), str) and metric["kind"].strip():
            kind = metric["kind"].strip()
        if isinstance(metric.get("weight"), (int, float)) and not isinstance(metric.get("weight"), bool):
            weight = float(metric["weight"])
    return ["--metric-kind", kind, "--metric-weight", str(weight)]


def refresh_seeds_for_config(
    config: Mapping[str, Any],
    config_path: Path,
    *,
    runs_root: Path | None = None,
    live_score_floor: float = -11.0,
    n_elite: int = 12,
    n_diverse: int = 3,
) -> dict[str, Any]:
    """Rebuild the config's seeds file from live elites + Dockstring fill."""
    out = resolve_seeds_path(config, config_path)
    if out is None:
        return {"skipped": True, "reason": "no round.seeds_file in config"}

    # Never clobber ablation dockstring-only / no-MolOpt seed artifacts with
    # multi-lineage live-run refresh (that previously contaminated this file).
    out_name = out.name.lower()
    if "dockstring-only" in out_name or "nomolopt" in out_name or "no_molopt" in out_name:
        return {
            "skipped": True,
            "reason": (
                f"refusing to refresh protected seeds file {out.name}; "
                "rebuild via scripts/_extract_dockstring_seeds.py"
            ),
            "out": str(out),
        }

    limits = _limits_from_config(config)
    prefix = campaign_run_id_prefix(config)
    argv = [
        "--out", str(out),
        "--runs-root", str(runs_root or (_ROOT / "runs")),
        "--live-score-floor", str(live_score_floor),
        "--n-elite", str(n_elite),
        "--n-diverse", str(n_diverse),
        "--min-mw", str(limits["min_mw"]),
        "--max-mw", str(limits["max_mw"]),
        "--max-heavy", str(limits["max_heavy"]),
        "--max-rot", str(limits["max_rot"]),
        "--run-id-prefix", prefix,
        *_metric_argv(config),
    ]
    module = _load_script(
        "refresh_multi_lineage_seeds_script",
        _ROOT / "scripts" / "refresh_multi_lineage_seeds.py",
    )
    # refresh script parses sys.argv inside main().
    old_argv = sys.argv
    try:
        sys.argv = ["refresh_multi_lineage_seeds.py", *argv]
        code = module.main()
    finally:
        sys.argv = old_argv
    if code != 0:
        raise RuntimeError(f"seed refresh failed with exit code {code}")
    return {
        "skipped": False,
        "out": str(out),
        "live_score_floor": live_score_floor,
        "run_id_prefix": prefix,
    }


def harvest_archive_for_config(
    config: Mapping[str, Any],
    config_path: Path,
    *,
    runs_glob: str | None = None,
) -> dict[str, Any]:
    """Merge run-level backtrack archives into the config's global archive path.

    By default only harvests archives under runs matching the campaign run-id
    prefix so LE and QED-pen series do not share members.
    """
    from strategy_planner.backtrack_archive import harvest_archives_into_global

    out = resolve_archive_path(config, config_path)
    planner = config.get("planner") if isinstance(config.get("planner"), Mapping) else {}
    score_threshold = float(planner.get("backtrack_score_threshold", -11.0))
    max_similarity = float(planner.get("backtrack_max_similarity", 0.55))
    max_per_scaffold = int(planner.get("backtrack_max_per_scaffold", 1))
    max_size = int(planner.get("global_backtrack_max_size", 96))
    prefix = campaign_run_id_prefix(config)
    pattern = runs_glob or f"runs/{prefix}*/**/backtrack_archive.json"

    paths = sorted(
        p
        for p in _ROOT.glob(pattern)
        if p.is_file() and p.name == "backtrack_archive.json"
    )
    preferred: list[Path] = []
    seen_runs: set[Path] = set()
    runs_root = (_ROOT / "runs").resolve()
    for path in paths:
        # Prefer runs/<run_id>/backtrack_archive.json (parent is the run dir).
        run_dir = path.parent
        if run_dir.parent.resolve() != runs_root:
            # Nested path: walk up to the runs/<id> ancestor.
            cursor = path.parent
            while cursor.parent.resolve() != runs_root and cursor.parent != cursor:
                cursor = cursor.parent
            run_dir = cursor
        if not (run_dir.name == prefix or run_dir.name.startswith(prefix + "_")):
            continue
        if run_dir in seen_runs:
            continue
        seen_runs.add(run_dir)
        preferred.append(path)

    metric = (
        config.get("optimization_metric")
        if isinstance(config.get("optimization_metric"), Mapping)
        else {}
    )
    required_kind = metric.get("kind") if isinstance(metric, Mapping) else None
    required_weight = None
    if isinstance(metric, Mapping) and metric.get("weight") is not None:
        try:
            required_weight = float(metric["weight"])
        except (TypeError, ValueError):
            required_weight = None
    archive = harvest_archives_into_global(
        preferred,
        out,
        score_threshold=score_threshold,
        max_similarity=max_similarity,
        max_per_scaffold=max_per_scaffold,
        max_size=max_size,
        required_metric_kind=required_kind if isinstance(required_kind, str) else None,
        required_metric_weight=required_weight,
    )
    return {
        "skipped": False,
        "out": str(out),
        "sources": len(preferred),
        "run_id_prefix": prefix,
        "members": len(archive.members),
        "best": archive.members[0].score if archive.members else None,
        "worst": archive.members[-1].score if archive.members else None,
        "global_backtrack_enabled": bool(planner.get("global_backtrack")),
        "required_metric_kind": required_kind,
    }


def run_preflight(
    config: Mapping[str, Any],
    config_path: Path,
    *,
    refresh_seeds: bool = True,
    harvest_archive: bool = True,
    live_score_floor: float = -11.0,
) -> dict[str, Any]:
    """Optional seed refresh + archive harvest before a campaign launch."""
    result: dict[str, Any] = {"refresh_seeds": None, "harvest_archive": None}
    if refresh_seeds:
        result["refresh_seeds"] = refresh_seeds_for_config(
            config,
            config_path,
            live_score_floor=live_score_floor,
        )
    else:
        result["refresh_seeds"] = {"skipped": True, "reason": "disabled"}
    if harvest_archive:
        result["harvest_archive"] = harvest_archive_for_config(config, config_path)
    else:
        result["harvest_archive"] = {"skipped": True, "reason": "disabled"}
    return result


def preflight_summary_json(result: Mapping[str, Any]) -> str:
    return json.dumps(result, indent=2, default=str)
