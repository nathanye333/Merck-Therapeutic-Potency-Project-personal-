#!/usr/bin/env python3
"""Inject diverse, objective-compatible MolOpt hits into the F2 QED-pen seeds."""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
from pathlib import Path

from rdkit import Chem, DataStructs
from rdkit.Chem import QED

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from docking_selection.fingerprints import Fingerprinter  # noqa: E402


def candidates(results_root: Path, *, baseline: float, qed_floor: float) -> list[dict]:
    fingerprinter = Fingerprinter()
    by_key: dict[str, dict] = {}
    paths = sorted(results_root.glob("*/F2_qed-pen-v3/trial-*.json"))
    if not paths:
        raise FileNotFoundError(f"No F2 QED-pen MolOpt trials under {results_root}")

    for path in paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        smiles_rows = payload.get("new_smiles") or []
        scores = payload.get("scores") or []
        raw_rows = payload.get("raw_scores") or []
        if not (len(smiles_rows) == len(scores) == len(raw_rows)):
            raise ValueError(f"Mismatched MolOpt arrays in {path}")

        for index, (smiles, oracle_score, raw) in enumerate(zip(smiles_rows, scores, raw_rows)):
            if oracle_score is None or not isinstance(raw, dict):
                continue
            try:
                f2 = float(raw["F2"])
                reported_qed = float(raw["QED"])
                score = float(oracle_score)
                canonical = fingerprinter.canonical(smiles)
                mol = fingerprinter.mol(canonical)
                qed = float(QED.qed(mol))
            except (KeyError, TypeError, ValueError):
                continue
            objective = f2 + 10.0 * (1.0 - qed)
            if not all(math.isfinite(value) for value in (f2, reported_qed, qed, score, objective)):
                continue
            if abs(qed - reported_qed) > 1e-8 or abs(score + objective) > 1e-8:
                continue
            if objective >= baseline or qed < qed_floor:
                continue
            key = Chem.MolToInchiKey(mol)
            row = {
                "smiles": canonical,
                "inchikey": key,
                "score": objective,
                "score_source": (
                    f"official_results/molopt/{path.parent.parent.name}/"
                    f"F2_qed-pen-v3/{path.name}#{index}"
                ),
                "score_metric": "f2_qed_pen",
                "score_is_objective": True,
                "scaffold": fingerprinter.scaffold(canonical, generic=False),
                "generic_scaffold": fingerprinter.scaffold(canonical, generic=True),
                "role": "elite",
                "top_fraction": None,
                "objective_score": objective,
                "qed": round(qed, 4),
                "_fp": fingerprinter.fingerprint(canonical),
            }
            previous = by_key.get(key)
            if previous is None or objective < previous["score"]:
                by_key[key] = row
    return sorted(by_key.values(), key=lambda row: row["score"])


def select_diverse(rows: list[dict], *, limit: int, max_similarity: float) -> list[dict]:
    selected: list[dict] = []
    fingerprints = []
    scaffolds: set[str] = set()
    for row in rows:
        scaffold = row["generic_scaffold"]
        if scaffold in scaffolds:
            continue
        fp = row["_fp"]
        if fingerprints and max(DataStructs.BulkTanimotoSimilarity(fp, fingerprints)) > max_similarity:
            continue
        selected.append(row)
        fingerprints.append(fp)
        scaffolds.add(scaffold)
        if len(selected) >= limit:
            break
    return selected


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--results-root", type=Path, default=ROOT / "official_results" / "molopt"
    )
    parser.add_argument(
        "--seeds", type=Path, default=ROOT / "configs" / "seeds-f2-qed-pen.json"
    )
    parser.add_argument("--baseline", type=float, default=-10.58806696678312)
    parser.add_argument("--qed-floor", type=float, default=0.75)
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--max-similarity", type=float, default=0.65)
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip InChIKeys already present in the seeds elite portfolio.",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    payload = json.loads(args.seeds.read_text(encoding="utf-8"))
    existing = payload["roles"]["elite"]
    existing_keys = {
        row.get("inchikey")
        for row in existing
        if isinstance(row.get("inchikey"), str) and row.get("inchikey")
    }

    rows = candidates(args.results_root, baseline=args.baseline, qed_floor=args.qed_floor)
    if args.skip_existing:
        rows = [row for row in rows if row["inchikey"] not in existing_keys]
    picked = select_diverse(rows, limit=args.limit, max_similarity=args.max_similarity)
    if not picked:
        raise RuntimeError("No objective-compatible MolOpt seeds passed the diversity filters")

    for row in picked:
        row.pop("_fp", None)
    print(f"eligible={len(rows)} selected={len(picked)}")
    for row in picked:
        print(f"{row['score']:.6f} QED={row['qed']:.4f} {row['smiles']}")
    if args.dry_run:
        return 0

    objective_existing = [row for row in existing if row.get("score_is_objective")]
    non_objective = [row for row in existing if not row.get("score_is_objective")]
    picked_keys = {row["inchikey"] for row in picked}
    objective_existing = [row for row in objective_existing if row.get("inchikey") not in picked_keys]
    # Keep current objective elites first when appending a second MolOpt wave.
    payload["roles"]["elite"] = (
        (objective_existing + picked) if args.skip_existing else (picked + objective_existing)
    ) + non_objective
    payload.setdefault("warnings", []).append(
        f"Injected {len(picked)} diverse F2 QED-pen MolOpt seeds beating {args.baseline}."
    )
    payload.setdefault("pools", {})["molopt_candidates"] = {
        "eligible": len(rows),
        "selected": len(picked),
        "baseline": args.baseline,
        "qed_floor": args.qed_floor,
        "max_similarity": args.max_similarity,
        "skip_existing": bool(args.skip_existing),
    }

    backup = args.seeds.with_suffix(args.seeds.suffix + ".bak_molopt")
    shutil.copy2(args.seeds, backup)
    args.seeds.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"wrote={args.seeds} backup={backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
