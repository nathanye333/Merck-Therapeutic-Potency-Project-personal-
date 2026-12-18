#!/usr/bin/env python3
"""Rebuild configs/seeds.json with 1 Murcko per elite (live docks first, Dockstring fill).

Ranks live elites in the campaign's optimization_metric units (raw docking or
f = F2+10(1-QED)). Only harvests runs whose directory name matches --run-id-prefix
so LE / QED-pen campaigns do not contaminate each other.

Example:
  python scripts/refresh_multi_lineage_seeds.py
  python scripts/refresh_multi_lineage_seeds.py --n-elite 12 --n-diverse 3
  python scripts/refresh_multi_lineage_seeds.py --out configs/seeds-f2-qed-pen.json \\
      --run-id-prefix team_f2_qed_pen --metric-kind f2_qed_pen --live-score-floor -8.5 \\
      --min-mw 0 --max-mw 2000 --max-heavy 150 --max-rot 50
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from rdkit import Chem, DataStructs
from rdkit.Chem import Descriptors, QED, rdMolDescriptors

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from docking_selection.dockstring_data import (  # noqa: E402
    DockstringDataset,
    select_seed_portfolio,
)
from docking_selection.fingerprints import Fingerprinter  # noqa: E402
from docking_selection.optimization_metric import (  # noqa: E402
    KIND_DOCKING,
    KIND_F2_QED_PEN,
    OptimizationMetric,
)


def _mol_ok(smiles: str, *, min_mw: float, max_mw: float, max_heavy: int, max_rot: int) -> bool:
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return False
    mw = Descriptors.MolWt(mol)
    if not (min_mw <= mw <= max_mw):
        return False
    if rdMolDescriptors.CalcNumHeavyAtoms(mol) > max_heavy:
        return False
    if rdMolDescriptors.CalcNumRotatableBonds(mol) > max_rot:
        return False
    return True


def _inchikey(smiles: str) -> str | None:
    mol = Chem.MolFromSmiles(smiles)
    return Chem.MolToInchiKey(mol) if mol is not None else None


def _qed(smiles: str) -> float | None:
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    try:
        return float(QED.qed(mol))
    except Exception:
        return None


def _match_run_prefix(name: str, prefix: str | None) -> bool:
    if not prefix:
        return name.startswith("team_f2_")
    return name == prefix or name.startswith(prefix + "_")


def _ranking_score(
    *,
    smiles: str,
    raw_score: float,
    metric: OptimizationMetric,
    already_metric: bool,
) -> tuple[float, float | None, float | None]:
    """Return (ranking_score, objective_score_or_None, qed_or_None)."""
    qed = _qed(smiles)
    if metric.is_identity:
        return float(raw_score), None, qed
    score = float(raw_score)
    # Early f2_qed_pen runs sometimes wrote raw F2 into elites.json while declaring
    # the f endpoint. If treating score as f implies an absurd raw F2, remap.
    if already_metric and qed is not None:
        implied_raw = score - float(metric.weight) * (1.0 - float(qed))
        if implied_raw < -17.0:
            already_metric = False
    if already_metric:
        # Live elites from same-metric runs already store f in ``score``.
        return score, score, qed
    try:
        objective = float(metric.from_docking(score, smiles=smiles, qed=qed))
    except ValueError:
        return score, None, qed
    return objective, objective, qed


def _run_metric_kind(run_dir: Path) -> str | None:
    """Best-effort: read optimization_metric.kind from a round analysis in this run."""
    for analysis_path in sorted(run_dir.glob("round_*/docking_analysis.json"), reverse=True):
        try:
            data = json.loads(analysis_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        block = data.get("optimization_metric")
        if isinstance(block, dict) and isinstance(block.get("kind"), str):
            return block["kind"]
        # Older runs: endpoint name (string or {"name": "..."}).
        raw_endpoint = data.get("endpoint")
        if isinstance(raw_endpoint, dict):
            endpoint = raw_endpoint.get("name")
        else:
            endpoint = raw_endpoint
        if not isinstance(endpoint, str):
            continue
        if endpoint == "F2_qed_pen":
            return KIND_F2_QED_PEN
        if endpoint in {"F2_docking_score", "F2"}:
            return KIND_DOCKING
    return None


def _harvest_live(
    runs_root: Path,
    fingerprinter: Fingerprinter,
    *,
    score_floor: float,
    limits: dict,
    metric: OptimizationMetric,
    run_id_prefix: str | None,
) -> list[dict]:
    by_key: dict[str, dict] = {}
    run_dirs = sorted(
        (p for p in runs_root.iterdir() if p.is_dir() and _match_run_prefix(p.name, run_id_prefix)),
        key=lambda p: p.stat().st_mtime,
    )
    for run_dir in run_dirs:
        source_kind = _run_metric_kind(run_dir)
        # Same kind (or unknown under an explicit campaign prefix) → score already in
        # metric units. Cross-metric leftovers are remapped from raw docking + QED.
        if source_kind is None:
            already_metric = bool(run_id_prefix) or metric.is_identity
        else:
            already_metric = source_kind == metric.kind
        for elites_path in run_dir.glob("round_*/elites.json"):
            try:
                data = json.loads(elites_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            round_name = elites_path.parent.name
            for mem in data.get("members") or []:
                smiles = mem.get("smiles")
                raw = mem.get("score")
                if not smiles or raw is None:
                    continue
                try:
                    raw_score = float(raw)
                except (TypeError, ValueError):
                    continue
                if not _mol_ok(smiles, **limits):
                    continue
                ranking, objective, qed = _ranking_score(
                    smiles=smiles,
                    raw_score=raw_score,
                    metric=metric,
                    already_metric=bool(already_metric),
                )
                if ranking > score_floor:
                    continue
                try:
                    key = _inchikey(smiles)
                    scaf = fingerprinter.scaffold(smiles, generic=False)
                    gen = fingerprinter.scaffold(smiles, generic=True)
                    bits = fingerprinter.fingerprint(smiles)
                except ValueError:
                    continue
                if not key:
                    continue
                # Keep score = raw docking when we remapped; when live elites already
                # store f in score, mark score_is_objective so known-score loaders
                # do not apply the QED penalty twice.
                if metric.is_identity:
                    stored_score = ranking
                    score_is_objective = False
                elif already_metric:
                    stored_score = ranking
                    score_is_objective = True
                else:
                    stored_score = raw_score
                    score_is_objective = False
                rec = {
                    "smiles": smiles,
                    "inchikey": key,
                    "score": stored_score,
                    "score_source": f"live_run_{run_dir.name}_{round_name}",
                    "score_metric": metric.kind,
                    "score_is_objective": score_is_objective,
                    "scaffold": scaf,
                    "generic_scaffold": gen,
                    "role": "elite",
                    "top_fraction": None,
                    "candidate_id": mem.get("candidate_id"),
                    "_fp": bits,
                    "_rank": ranking,
                }
                if objective is not None:
                    rec["objective_score"] = objective
                if qed is not None:
                    rec["qed"] = round(qed, 4)
                prev = by_key.get(key)
                if prev is None or ranking < float(prev.get("_rank", prev["score"])):
                    by_key[key] = rec
    return sorted(by_key.values(), key=lambda r: (r.get("_rank", r["score"]), r["inchikey"]))


def _load_force_includes(
    paths: list[Path],
    fingerprinter: Fingerprinter,
    *,
    limits: dict,
    metric: OptimizationMetric,
) -> list[dict]:
    """Load forced elites from HIT/seed JSON cards (smiles + score).

    Ranking uses the campaign ``metric`` (objective_score / score_metric when present,
    else F2→f remap). Cards with only raw docking scores are remapped.
    """
    out: list[dict] = []
    seen: set[str] = set()
    for path in paths:
        raw = json.loads(path.read_text(encoding="utf-8"))
        cards = raw if isinstance(raw, list) else [raw]
        # Also accept portfolio-shaped {"roles": {"elite": [...]}}
        if isinstance(raw, dict) and "roles" in raw:
            cards = list(raw["roles"].get("elite") or []) + list(
                raw["roles"].get("diverse") or []
            )
        for card in cards:
            if not isinstance(card, dict):
                continue
            smiles = card.get("smiles")
            if not smiles or smiles in seen:
                continue
            score = card.get("objective_score")
            already_metric = False
            if score is not None:
                already_metric = True
            elif card.get("score_metric") == metric.kind and card.get("score") is not None:
                score = card.get("score")
                already_metric = True
            else:
                score = card.get("score")
                if score is None:
                    score = (
                        card.get("score_seed974528263")
                        or card.get("score_seed5")
                        or card.get("score_seed42")
                    )
            if score is None:
                continue
            try:
                raw_score = float(score)
            except (TypeError, ValueError):
                continue
            if not _mol_ok(smiles, **limits):
                continue
            try:
                key = _inchikey(smiles)
                scaf = fingerprinter.scaffold(smiles, generic=False)
                gen = fingerprinter.scaffold(smiles, generic=True)
                bits = fingerprinter.fingerprint(smiles)
            except ValueError:
                continue
            if not key:
                continue
            ranking, objective, qed = _ranking_score(
                smiles=smiles,
                raw_score=raw_score,
                metric=metric,
                already_metric=already_metric,
            )
            seen.add(smiles)
            mol = Chem.MolFromSmiles(smiles)
            if metric.is_identity:
                stored_score = ranking
                score_is_objective = False
            elif already_metric:
                stored_score = ranking
                score_is_objective = True
            else:
                stored_score = raw_score
                score_is_objective = False
            rec = {
                "smiles": smiles,
                "inchikey": key,
                "score": stored_score,
                "score_source": card.get("score_source")
                or f"force_include_{path.name}",
                "score_metric": metric.kind,
                "score_is_objective": score_is_objective,
                "scaffold": scaf,
                "generic_scaffold": gen,
                "role": "elite",
                "top_fraction": None,
                "candidate_id": card.get("candidate_id"),
                "qed": qed if qed is not None else (
                    float(QED.qed(mol)) if mol is not None else None
                ),
                "mw": float(Descriptors.MolWt(mol)) if mol is not None else None,
                "heavy_atoms": int(rdMolDescriptors.CalcNumHeavyAtoms(mol))
                if mol is not None
                else None,
                "rotatable_bonds": int(rdMolDescriptors.CalcNumRotatableBonds(mol))
                if mol is not None
                else None,
                "_fp": bits,
                "_rank": ranking,
            }
            if objective is not None:
                rec["objective_score"] = objective
            out.append(rec)
    return sorted(out, key=lambda r: (r.get("_rank", r["score"]), r["inchikey"]))


def _pick_elites(
    ranked: list[dict],
    *,
    n_elite: int,
    max_sim: float,
    forced: list[dict] | None = None,
) -> list[dict]:
    elites: list[dict] = []
    used_gen: set[str] = set()
    used_keys: set[str] = set()
    fps: list = []
    for rec in forced or []:
        if len(elites) >= n_elite:
            break
        key = rec.get("inchikey") or rec["smiles"]
        if key in used_keys:
            continue
        elites.append(rec)
        fps.append(rec["_fp"])
        used_keys.add(key)
        gen = rec.get("generic_scaffold") or ""
        if gen:
            used_gen.add(gen)
    for rec in ranked:
        if len(elites) >= n_elite:
            break
        key = rec.get("inchikey") or rec["smiles"]
        if key in used_keys:
            continue
        gen = rec.get("generic_scaffold") or ""
        if gen and gen in used_gen:
            continue
        this_fp = rec["_fp"]
        if fps and max(DataStructs.BulkTanimotoSimilarity(this_fp, fps)) > max_sim:
            continue
        elites.append(rec)
        fps.append(this_fp)
        used_keys.add(key)
        if gen:
            used_gen.add(gen)
    return elites


def _annotate_dataset_item(item: dict, metric: OptimizationMetric) -> dict | None:
    """Attach metric ranking fields to a Dockstring portfolio row."""
    smiles = item.get("smiles")
    raw = item.get("score")
    if not smiles or raw is None:
        return None
    try:
        raw_score = float(raw)
    except (TypeError, ValueError):
        return None
    ranking, objective, qed = _ranking_score(
        smiles=smiles,
        raw_score=raw_score,
        metric=metric,
        already_metric=False,
    )
    out = {
        **item,
        "score": raw_score,
        "score_metric": metric.kind,
        "score_is_objective": False,
        "score_source": item.get("score_source") or "dockstring_dataset",
        "_rank": ranking,
    }
    if objective is not None:
        out["objective_score"] = objective
    if qed is not None:
        out["qed"] = round(qed, 4)
    return out


def _fill_from_dockstring(
    elites: list[dict],
    dataset: DockstringDataset,
    fingerprinter: Fingerprinter,
    *,
    n_elite: int,
    max_sim: float,
    limits: dict,
    metric: OptimizationMetric,
) -> list[dict]:
    if len(elites) >= n_elite:
        return elites
    used_gen = {e.get("generic_scaffold") for e in elites if e.get("generic_scaffold")}
    fps = [e["_fp"] for e in elites]
    # Oversample by raw F2, then re-rank by the campaign metric (f when QED-pen).
    port = select_seed_portfolio(
        dataset,
        fingerprinter=fingerprinter,
        n_elite=max(80, n_elite * 8),
        n_diverse=0,
        top_fraction=0.05 if not metric.is_identity else 0.01,
        elite_max_similarity=max_sim,
    )
    annotated: list[dict] = []
    for item in port["roles"]["elite"]:
        row = _annotate_dataset_item(item, metric)
        if row is None:
            continue
        annotated.append(row)
    annotated.sort(key=lambda r: (r["_rank"], r.get("inchikey") or r["smiles"]))
    for item in annotated:
        if len(elites) >= n_elite:
            break
        smiles = item["smiles"]
        gen = item.get("generic_scaffold") or ""
        if gen and gen in used_gen:
            continue
        if not _mol_ok(smiles, **limits):
            continue
        try:
            this_fp = fingerprinter.fingerprint(smiles)
        except ValueError:
            continue
        if fps and max(DataStructs.BulkTanimotoSimilarity(this_fp, fps)) > max_sim:
            continue
        elites.append({**item, "role": "elite", "_fp": this_fp})
        fps.append(this_fp)
        if gen:
            used_gen.add(gen)
    return elites


def _pick_diverse(
    elites: list[dict],
    dataset: DockstringDataset,
    fingerprinter: Fingerprinter,
    *,
    n_diverse: int,
    max_sim: float,
    limits: dict,
    live_pool: list[dict] | None = None,
    metric: OptimizationMetric,
) -> list[dict]:
    used_gen = {e.get("generic_scaffold") for e in elites if e.get("generic_scaffold")}
    used_smiles = {e["smiles"] for e in elites}
    used_keys = {e.get("inchikey") or e["smiles"] for e in elites}
    fps = [e["_fp"] for e in elites]
    diverse: list[dict] = []

    # Prefer leftover live docks (stronger / campaign-relevant) before Dockstring.
    for rec in live_pool or []:
        if len(diverse) >= n_diverse:
            break
        key = rec.get("inchikey") or rec["smiles"]
        if key in used_keys or rec["smiles"] in used_smiles:
            continue
        gen = rec.get("generic_scaffold") or ""
        if gen and gen in used_gen:
            continue
        this_fp = rec["_fp"]
        if fps and max(DataStructs.BulkTanimotoSimilarity(this_fp, fps)) > max_sim:
            continue
        diverse.append({**rec, "role": "diverse"})
        used_smiles.add(rec["smiles"])
        used_keys.add(key)
        if gen:
            used_gen.add(gen)
        fps.append(this_fp)

    if len(diverse) >= n_diverse:
        return diverse

    port = select_seed_portfolio(
        dataset,
        fingerprinter=fingerprinter,
        n_elite=5,
        n_diverse=max(40, n_diverse * 8),
        top_fraction=0.05 if not metric.is_identity else 0.02,
        diverse_fraction=0.20 if not metric.is_identity else 0.15,
        elite_max_similarity=0.55,
        diverse_max_similarity=max_sim,
    )
    annotated = []
    for item in port["roles"]["diverse"]:
        row = _annotate_dataset_item(item, metric)
        if row is not None:
            annotated.append(row)
    # MaxMin already did diversity on the raw pool; keep that order but prefer better metric.
    annotated.sort(key=lambda r: (r["_rank"], r.get("inchikey") or r["smiles"]))
    for item in annotated:
        if len(diverse) >= n_diverse:
            break
        smiles = item["smiles"]
        gen = item.get("generic_scaffold") or ""
        if smiles in used_smiles or (gen and gen in used_gen):
            continue
        if not _mol_ok(smiles, **limits):
            continue
        try:
            this_fp = fingerprinter.fingerprint(smiles)
        except ValueError:
            continue
        if fps and max(DataStructs.BulkTanimotoSimilarity(this_fp, fps)) > max_sim:
            continue
        diverse.append({**item, "role": "diverse", "_fp": this_fp})
        used_smiles.add(smiles)
        if gen:
            used_gen.add(gen)
        fps.append(this_fp)
    return diverse


def _strip_fp(rows: list[dict]) -> list[dict]:
    out = []
    for row in rows:
        clean = {k: v for k, v in row.items() if k not in {"_fp", "_rank"}}
        out.append(clean)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=_ROOT / "configs" / "seeds.json")
    parser.add_argument("--runs-root", type=Path, default=_ROOT / "runs")
    parser.add_argument("--dataset", type=Path, default=_ROOT / "data" / "dockstring-dataset.tsv")
    parser.add_argument("--n-elite", type=int, default=12)
    parser.add_argument("--n-diverse", type=int, default=3)
    parser.add_argument("--elite-max-similarity", type=float, default=0.55)
    parser.add_argument("--diverse-max-similarity", type=float, default=0.40)
    parser.add_argument("--live-score-floor", type=float, default=-11.0)
    parser.add_argument("--min-mw", type=float, default=200.0)
    parser.add_argument("--max-mw", type=float, default=500.0)
    parser.add_argument("--max-heavy", type=int, default=36)
    parser.add_argument("--max-rot", type=int, default=8)
    parser.add_argument(
        "--accept-tag",
        type=str,
        default=None,
        help="Override parameters.accept label (default encodes MW/HA/rot limits).",
    )
    parser.add_argument(
        "--force-include",
        type=Path,
        action="append",
        default=[],
        help="JSON HIT/seed card(s) to pin as elites (repeatable).",
    )
    parser.add_argument(
        "--run-id-prefix",
        type=str,
        default=None,
        help=(
            "Only harvest runs whose directory name equals PREFIX or PREFIX_*. "
            "Default: all team_f2_* (legacy). Pass team_f2_qed_pen to isolate QED-pen."
        ),
    )
    parser.add_argument(
        "--metric-kind",
        type=str,
        default=KIND_DOCKING,
        choices=sorted({KIND_DOCKING, KIND_F2_QED_PEN}),
        help="Optimization metric used to rank live + Dockstring fill (default: docking).",
    )
    parser.add_argument(
        "--metric-weight",
        type=float,
        default=10.0,
        help="Weight for f2_qed_pen (ignored for docking).",
    )
    args = parser.parse_args()

    limits = {
        "min_mw": float(args.min_mw),
        "max_mw": float(args.max_mw),
        "max_heavy": int(args.max_heavy),
        "max_rot": int(args.max_rot),
    }
    accept_tag = args.accept_tag or (
        f"team_limits_mw{int(limits['min_mw'])}_{int(limits['max_mw'])}"
        f"_ha{limits['max_heavy']}_rot{limits['max_rot']}"
    )
    metric = OptimizationMetric(
        kind=str(args.metric_kind),
        weight=float(args.metric_weight),
        direction="minimize",
    )
    fingerprinter = Fingerprinter()
    forced = _load_force_includes(
        list(args.force_include), fingerprinter, limits=limits, metric=metric
    )
    print(f"force-include elites: {len(forced)}")
    print(
        f"metric={metric.kind} weight={metric.weight} "
        f"run_id_prefix={args.run_id_prefix or 'team_f2_*'}"
    )
    ranked = _harvest_live(
        args.runs_root,
        fingerprinter,
        score_floor=args.live_score_floor,
        limits=limits,
        metric=metric,
        run_id_prefix=args.run_id_prefix,
    )
    print(f"live candidates: {len(ranked)}")
    elites = _pick_elites(
        ranked,
        n_elite=args.n_elite,
        max_sim=args.elite_max_similarity,
        forced=forced,
    )
    print(f"live-picked elites: {len(elites)}")

    if not args.dataset.is_file():
        print(f"dataset missing: {args.dataset}", file=sys.stderr)
        return 1
    dataset = DockstringDataset.load(args.dataset, "F2")
    elites = _fill_from_dockstring(
        elites,
        dataset,
        fingerprinter,
        n_elite=args.n_elite,
        max_sim=args.elite_max_similarity,
        limits=limits,
        metric=metric,
    )
    print(f"elites after Dockstring fill: {len(elites)}")
    diverse = _pick_diverse(
        elites,
        dataset,
        fingerprinter,
        n_diverse=args.n_diverse,
        max_sim=args.diverse_max_similarity,
        limits=limits,
        live_pool=ranked,
        metric=metric,
    )
    print(f"diverse: {len(diverse)}")

    elites.sort(key=lambda r: (r.get("_rank", r["score"]), r.get("inchikey") or ""))
    portfolio = {
        "schema_version": 1,
        "target": "F2",
        "docking_seed": 974528263,
        "objective": (
            "minimize F2 + 10*(1-QED)" if metric.kind == KIND_F2_QED_PEN else "minimize F2"
        ),
        "optimization_metric": metric.to_dict(),
        "roles": {
            "elite": _strip_fp(elites),
            "diverse": _strip_fp(diverse),
        },
        "parameters": {
            "n_elite": args.n_elite,
            "n_diverse": args.n_diverse,
            "elite_max_similarity": args.elite_max_similarity,
            "diverse_max_similarity": args.diverse_max_similarity,
            "max_per_generic_scaffold": 1,
            "live_score_floor": args.live_score_floor,
            "run_id_prefix": args.run_id_prefix,
            "accept": accept_tag,
            "limits": {
                "min_mw": limits["min_mw"],
                "max_mw": limits["max_mw"],
                "max_heavy_atoms": limits["max_heavy"],
                "max_rotatable_bonds": limits["max_rot"],
            },
            "fingerprint": fingerprinter.signature(),
        },
        "pools": {
            "live_candidates": {
                "size": len(ranked),
                "score_threshold": args.live_score_floor,
            }
        },
        "dataset": {
            "path": str(args.dataset),
            "note": (
                "Elites prefer live multi-run docks (1 Murcko each) scoped by run_id_prefix; "
                "shortfall + diverse from Dockstring re-ranked by optimization_metric."
            ),
        },
        "warnings": [
            (
                f"Refreshed for multi-lineage: {len(elites)} elites / "
                f"{len({e.get('generic_scaffold') for e in elites})} Murckos; "
                f"{len(diverse)} diverse; live floor {args.live_score_floor}; "
                f"metric={metric.kind}; prefix={args.run_id_prefix or 'team_f2_*'}."
            )
        ],
    }

    out = args.out
    if out.is_file():
        backup = out.with_suffix(".json.bak")
        shutil.copy2(out, backup)
        print(f"backed up -> {backup}")
    out.write_text(json.dumps(portfolio, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    for e in elites:
        rank = e.get("objective_score", e.get("_rank", e["score"]))
        print(
            f"  elite {float(rank):6.2f}  "
            f"{(e.get('score_source') or '')[:48]:48}  "
            f"{(e.get('generic_scaffold') or '')[:36]}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
