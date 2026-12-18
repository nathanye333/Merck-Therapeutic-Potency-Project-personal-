#!/usr/bin/env python3
"""Precompute Morgan-Tanimoto novelty/diversity stats for poster figures.

Matched comparison protocol: **top-30 vs top-30** by the same objective.
Intended to run in the project venv (WSL: `.venv/bin/python`), where RDKit works.
Writes ``scripts/outputs/poster_findings/diversity_novelty_stats.json``.
"""
from __future__ import annotations

import json
import math
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rdkit.Chem import Descriptors, MolFromSmiles, QED  # noqa: E402

from docking_selection.fingerprints import (  # noqa: E402
    Fingerprinter,
    internal_diversity,
    max_similarity,
    tanimoto,
)

OUT = ROOT / "scripts" / "outputs" / "poster_findings"
OUT.mkdir(parents=True, exist_ok=True)

TOP_N = 30
MW_MAX = 550.0
MOLOPT_METHODS = ("graph_ga", "bo_gp_exact", "selfies_ga", "random_zinc", "bo_gp_exact_ei")
RNG = random.Random(974528263)
FP = Fingerprinter()


def _fps(smiles_list: list[str]):
    out = []
    kept = []
    for smi in smiles_list:
        try:
            out.append(FP.fingerprint(smi))
            kept.append(smi)
        except Exception:
            continue
    return out, kept


def _scaffolds(smiles_list: list[str], *, generic: bool = True) -> set[str]:
    scaf = set()
    for smi in smiles_list:
        try:
            s = FP.scaffold(smi, generic=generic)
            if s:
                scaf.add(s)
        except Exception:
            continue
    return scaf


def _nn_sims(query_fps, ref_fps) -> list[float]:
    if not ref_fps:
        return []
    return [max_similarity(fp, ref_fps) for fp in query_fps]


def _pairwise_sample(fps, n_pairs: int = 5000) -> list[float]:
    if len(fps) < 2:
        return []
    sims = []
    n_pairs = min(n_pairs, len(fps) * (len(fps) - 1) // 2)
    for _ in range(max(1, n_pairs)):
        i = RNG.randrange(len(fps))
        j = RNG.randrange(len(fps) - 1)
        if j >= i:
            j += 1
        sims.append(tanimoto(fps[i], fps[j]))
    return sims


def _dedupe_best(rows: list[dict], *, key_fn, score_fn, n: int = TOP_N) -> list[dict]:
    """Keep best score per molecule key, then take top-n (lower/more-negative is better)."""
    best: dict[str, dict] = {}
    for row in rows:
        key = key_fn(row)
        if not key:
            continue
        score = score_fn(row)
        if score is None or not math.isfinite(score):
            continue
        prev = best.get(key)
        if prev is None or score < score_fn(prev):
            best[key] = row
    ranked = sorted(best.values(), key=score_fn)
    return ranked[:n]


def _mol_wt_ok(smiles: str, mw_max: float = MW_MAX) -> bool:
    mol = MolFromSmiles(smiles)
    if mol is None:
        return False
    return float(Descriptors.MolWt(mol)) <= mw_max


def _qed(smiles: str) -> float | None:
    mol = MolFromSmiles(smiles)
    if mol is None:
        return None
    try:
        return float(QED.qed(mol))
    except Exception:
        return None


def load_agentic_qed_pen_top30() -> list[dict]:
    seeds = json.loads((ROOT / "configs" / "seeds-f2-qed-pen.json").read_text(encoding="utf-8"))
    archive = json.loads((ROOT / "data" / "f2_qed_pen_global_backtrack_f.json").read_text(encoding="utf-8"))
    rows = []
    for e in seeds["roles"]["elite"]:
        rows.append(
            {
                "smiles": e["smiles"],
                "inchikey": e.get("inchikey"),
                "objective_score": float(e["objective_score"]),
                "source": "seeds",
            }
        )
    for m in archive["members"]:
        rows.append(
            {
                "smiles": m["smiles"],
                "inchikey": m.get("candidate_id"),
                "objective_score": float(m["objective_score"]),
                "source": "archive",
            }
        )
    return _dedupe_best(
        rows,
        key_fn=lambda r: str(r.get("inchikey") or r["smiles"]),
        score_fn=lambda r: float(r["objective_score"]),
        n=TOP_N,
    )


def load_agentic_f2_top30() -> list[dict]:
    top = json.loads((ROOT / "configs" / "top_molecules_qed.json").read_text(encoding="utf-8"))
    archive = json.loads((ROOT / "data" / "f2_global_backtrack.json").read_text(encoding="utf-8"))
    near = json.loads((ROOT / "data" / "f2_inlimit_near_hits_backtrack.json").read_text(encoding="utf-8"))
    rows = []
    for m in top["molecules"]:
        rows.append(
            {
                "smiles": m["smiles"],
                "inchikey": m.get("inchikey"),
                "dock": float(m["docking_score"]),
                "source": "top_molecules",
            }
        )
    for m in archive["members"] + near["members"]:
        rows.append(
            {
                "smiles": m["smiles"],
                "inchikey": m.get("candidate_id"),
                "dock": float(m["score"]),
                "source": "archive",
            }
        )
    return _dedupe_best(
        rows,
        key_fn=lambda r: str(r.get("inchikey") or r["smiles"]),
        score_fn=lambda r: float(r["dock"]),
        n=TOP_N,
    )


def _iter_molopt_trials(endpoint: str):
    official = ROOT / "official_results" / "molopt"
    for method in MOLOPT_METHODS:
        base = official / method / endpoint
        if not base.exists():
            continue
        for trial in sorted(base.glob("trial-*.json")):
            yield method, trial, json.loads(trial.read_text(encoding="utf-8"))


def load_molopt_qed_pen_top30() -> list[dict]:
    rows = []
    for method, trial, data in _iter_molopt_trials("F2_qed-pen-v3"):
        smiles = data.get("new_smiles") or []
        raw = data.get("raw_scores") or []
        scores = data.get("scores") or []
        n = max(len(smiles), len(raw), len(scores))
        for i in range(n):
            smi = smiles[i] if i < len(smiles) else None
            if not smi or not _mol_wt_ok(smi):
                continue
            obj = None
            if i < len(raw) and isinstance(raw[i], dict) and raw[i].get("F2") is not None and raw[i].get("QED") is not None:
                obj = float(raw[i]["F2"]) + 10.0 * (1.0 - float(raw[i]["QED"]))
            elif i < len(scores) and isinstance(scores[i], (int, float)):
                # stored as maximized positive score in some dumps
                obj = -float(scores[i])
            if obj is None:
                continue
            rows.append(
                {
                    "smiles": smi,
                    "objective_score": obj,
                    "source": f"{method}/{trial.name}",
                }
            )
    return _dedupe_best(
        rows,
        key_fn=lambda r: r["smiles"],
        score_fn=lambda r: float(r["objective_score"]),
        n=TOP_N,
    )


def load_molopt_f2_top30() -> list[dict]:
    rows = []
    for method, trial, data in _iter_molopt_trials("F2"):
        smiles = data.get("new_smiles") or []
        raw = data.get("raw_scores") or []
        scores = data.get("scores") or []
        n = max(len(smiles), len(raw), len(scores))
        for i in range(n):
            smi = smiles[i] if i < len(smiles) else None
            if not smi or not _mol_wt_ok(smi):
                continue
            dock = None
            if i < len(raw) and isinstance(raw[i], dict) and raw[i].get("F2") is not None:
                dock = float(raw[i]["F2"])
            elif i < len(scores):
                s = scores[i]
                if isinstance(s, dict) and s.get("F2") is not None:
                    dock = -float(s["F2"])
                elif isinstance(s, (int, float)):
                    dock = -float(s)
            if dock is None:
                continue
            rows.append({"smiles": smi, "dock": dock, "source": f"{method}/{trial.name}"})
    # Fallback: root trial-*.json if official F2 missing
    if not rows:
        for trial in sorted(ROOT.glob("trial-*.json")):
            data = json.loads(trial.read_text(encoding="utf-8"))
            smiles = data.get("new_smiles") or []
            raw = data.get("raw_scores") or []
            for i, entry in enumerate(raw):
                if not isinstance(entry, dict) or entry.get("F2") is None:
                    continue
                smi = smiles[i] if i < len(smiles) else None
                if not smi or not _mol_wt_ok(smi):
                    continue
                rows.append({"smiles": smi, "dock": float(entry["F2"]), "source": trial.name})
    return _dedupe_best(
        rows,
        key_fn=lambda r: r["smiles"],
        score_fn=lambda r: float(r["dock"]),
        n=TOP_N,
    )


def load_dataset_f2_top30() -> list[dict]:
    path = ROOT / "data" / "dockstring-dataset.tsv"
    rows = []
    with path.open(encoding="utf-8") as f:
        header = f.readline().rstrip("\n").split("\t")
        smi_i = header.index("smiles")
        f2_i = header.index("F2")
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) <= max(smi_i, f2_i):
                continue
            try:
                score = float(parts[f2_i])
            except ValueError:
                continue
            smi = parts[smi_i]
            if not smi or not _mol_wt_ok(smi):
                continue
            rows.append({"smiles": smi, "dock": score, "source": "dockstring_dataset"})
    return _dedupe_best(
        rows,
        key_fn=lambda r: r["smiles"],
        score_fn=lambda r: float(r["dock"]),
        n=TOP_N,
    )


def load_dataset_qed_pen_top30() -> list[dict]:
    """Top-30 by f = F2 + 10(1-QED) over MW-filtered DOCKSTRING rows (QED via RDKit)."""
    path = ROOT / "data" / "dockstring-dataset.tsv"
    # Prefilter by F2 to avoid QED on all 260k
    candidates = []
    with path.open(encoding="utf-8") as f:
        header = f.readline().rstrip("\n").split("\t")
        smi_i = header.index("smiles")
        f2_i = header.index("F2")
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) <= max(smi_i, f2_i):
                continue
            try:
                score = float(parts[f2_i])
            except ValueError:
                continue
            candidates.append((score, parts[smi_i]))
    candidates.sort(key=lambda t: t[0])
    rows = []
    for dock, smi in candidates[:8000]:
        if not _mol_wt_ok(smi):
            continue
        qed = _qed(smi)
        if qed is None:
            continue
        rows.append(
            {
                "smiles": smi,
                "dock": dock,
                "qed": qed,
                "objective_score": float(dock) + 10.0 * (1.0 - qed),
                "source": "dockstring_dataset",
            }
        )
    return _dedupe_best(
        rows,
        key_fn=lambda r: r["smiles"],
        score_fn=lambda r: float(r["objective_score"]),
        n=TOP_N,
    )


def summarize_set(name: str, smiles: list[str], refs: dict[str, list]) -> dict:
    fps, kept = _fps(smiles)
    scaf = _scaffolds(kept, generic=True)
    # For n=30, use full pairwise when possible
    n_pairs = len(fps) * (len(fps) - 1) // 2 if len(fps) >= 2 else 0
    pairwise = _pairwise_sample(fps, n_pairs=max(n_pairs, 1)) if n_pairs else []
    # Exact internal diversity from Fingerprinter helper
    idiv = internal_diversity(fps)
    out = {
        "name": name,
        "n_input": len(smiles),
        "n_fp": len(fps),
        "n_generic_scaffolds": len(scaf),
        "internal_diversity": idiv,
        "mean_pairwise_tanimoto": (sum(pairwise) / len(pairwise)) if pairwise else None,
        "median_pairwise_tanimoto": sorted(pairwise)[len(pairwise) // 2] if pairwise else None,
        "scaffolds": sorted(scaf),
        "nn_to": {},
    }
    for ref_name, ref_fps in refs.items():
        nn = _nn_sims(fps, ref_fps)
        if not nn:
            continue
        nn_sorted = sorted(nn)
        out["nn_to"][ref_name] = {
            "n": len(nn),
            "mean_nn_tanimoto": sum(nn) / len(nn),
            "median_nn_tanimoto": nn_sorted[len(nn) // 2],
            "mean_novelty": sum(1.0 - x for x in nn) / len(nn),
            "fraction_nn_lt_0_4": sum(1 for x in nn if x < 0.4) / len(nn),
            "fraction_nn_lt_0_5": sum(1 for x in nn if x < 0.5) / len(nn),
            "fraction_nn_lt_0_6": sum(1 for x in nn if x < 0.6) / len(nn),
            "novelty_threshold": 0.5,
            "nn_tanimoto_sample": nn_sorted,
        }
    return out


def jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    u = a | b
    if not u:
        return 0.0
    return len(a & b) / len(u)


def main() -> None:
    print(f"matched top-{TOP_N} protocol (MW<={MW_MAX})")
    print("loading top-30 pools...")
    agentic_qed = load_agentic_qed_pen_top30()
    agentic_f2 = load_agentic_f2_top30()
    molopt_qed = load_molopt_qed_pen_top30()
    molopt_f2 = load_molopt_f2_top30()
    dataset_f2 = load_dataset_f2_top30()
    print("computing dataset QED-pen top-30 (RDKit QED on strong F2 slice)...")
    dataset_qed = load_dataset_qed_pen_top30()

    pools = {
        "agentic_qed_pen_top30": [r["smiles"] for r in agentic_qed],
        "molopt_qed_pen_top30": [r["smiles"] for r in molopt_qed],
        "dockstring_qed_pen_top30": [r["smiles"] for r in dataset_qed],
        "agentic_f2_top30": [r["smiles"] for r in agentic_f2],
        "molopt_f2_top30": [r["smiles"] for r in molopt_f2],
        "dockstring_f2_top30": [r["smiles"] for r in dataset_f2],
    }
    for k, v in pools.items():
        print(f"  {k}: {len(v)}")

    print("fingerprinting...")
    fps = {}
    kept = {}
    for name, smiles in pools.items():
        fps[name], kept[name] = _fps(smiles)

    # Matched refs: compare each top-30 against the other top-30s in the same objective family
    ref_map = {
        "agentic_qed_pen_top30": {
            "molopt_qed_pen_top30": fps["molopt_qed_pen_top30"],
            "dockstring_qed_pen_top30": fps["dockstring_qed_pen_top30"],
        },
        "molopt_qed_pen_top30": {
            "agentic_qed_pen_top30": fps["agentic_qed_pen_top30"],
            "dockstring_qed_pen_top30": fps["dockstring_qed_pen_top30"],
        },
        "dockstring_qed_pen_top30": {
            "agentic_qed_pen_top30": fps["agentic_qed_pen_top30"],
            "molopt_qed_pen_top30": fps["molopt_qed_pen_top30"],
        },
        "agentic_f2_top30": {
            "molopt_f2_top30": fps["molopt_f2_top30"],
            "dockstring_f2_top30": fps["dockstring_f2_top30"],
        },
        "molopt_f2_top30": {
            "agentic_f2_top30": fps["agentic_f2_top30"],
            "dockstring_f2_top30": fps["dockstring_f2_top30"],
        },
        "dockstring_f2_top30": {
            "agentic_f2_top30": fps["agentic_f2_top30"],
            "molopt_f2_top30": fps["molopt_f2_top30"],
        },
    }

    print("summarizing sets...")
    sets = {}
    for name, smiles in pools.items():
        sets[name] = summarize_set(name, smiles, ref_map[name])

    scaf_sets = {k: set(v["scaffolds"]) for k, v in sets.items()}
    labels = list(scaf_sets)
    jacc = {a: {b: jaccard(scaf_sets[a], scaf_sets[b]) for b in labels} for a in labels}
    for v in sets.values():
        v.pop("scaffolds", None)

    within = {}
    for name, smiles in pools.items():
        fp_list = fps[name]
        sims = _pairwise_sample(fp_list, n_pairs=max(1, len(fp_list) * (len(fp_list) - 1) // 2))
        within[name] = {
            "n_fp": len(fp_list),
            "internal_diversity": internal_diversity(fp_list),
            "pairwise_tanimoto_sample": sims,
            "mean_pairwise_tanimoto": (sum(sims) / len(sims)) if sims else None,
        }

    score_summary = {
        "agentic_qed_pen_top30": {
            "objective_best": agentic_qed[0]["objective_score"] if agentic_qed else None,
            "objective_median": agentic_qed[len(agentic_qed) // 2]["objective_score"] if agentic_qed else None,
        },
        "molopt_qed_pen_top30": {
            "objective_best": molopt_qed[0]["objective_score"] if molopt_qed else None,
            "objective_median": molopt_qed[len(molopt_qed) // 2]["objective_score"] if molopt_qed else None,
        },
        "dockstring_qed_pen_top30": {
            "objective_best": dataset_qed[0]["objective_score"] if dataset_qed else None,
            "objective_median": dataset_qed[len(dataset_qed) // 2]["objective_score"] if dataset_qed else None,
        },
        "agentic_f2_top30": {
            "dock_best": agentic_f2[0]["dock"] if agentic_f2 else None,
            "dock_median": agentic_f2[len(agentic_f2) // 2]["dock"] if agentic_f2 else None,
        },
        "molopt_f2_top30": {
            "dock_best": molopt_f2[0]["dock"] if molopt_f2 else None,
            "dock_median": molopt_f2[len(molopt_f2) // 2]["dock"] if molopt_f2 else None,
        },
        "dockstring_f2_top30": {
            "dock_best": dataset_f2[0]["dock"] if dataset_f2 else None,
            "dock_median": dataset_f2[len(dataset_f2) // 2]["dock"] if dataset_f2 else None,
        },
    }

    payload = {
        "protocol": {
            "top_n": TOP_N,
            "mw_max": MW_MAX,
            "selection": "best unique molecules by objective, then take top-N",
            "objectives": {
                "qed_pen": "f = F2 + 10*(1-QED) (minimize)",
                "f2": "F2 docking score (minimize)",
            },
        },
        "fingerprint": FP.signature(),
        "definition": {
            "novelty": "1 - max Morgan Tanimoto to the matched top-N reference set",
            "internal_diversity": "mean pairwise Morgan Tanimoto distance (1 - similarity)",
            "scaffold": "generic Bemis-Murcko",
        },
        "sets": sets,
        "scaffold_jaccard": jacc,
        "within_set": within,
        "score_summary": score_summary,
        "counts": {k: len(v) for k, v in pools.items()},
    }
    out_path = OUT / "diversity_novelty_stats.json"
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print("wrote", out_path)
    print("score_summary", json.dumps(score_summary, indent=2))


if __name__ == "__main__":
    main()
