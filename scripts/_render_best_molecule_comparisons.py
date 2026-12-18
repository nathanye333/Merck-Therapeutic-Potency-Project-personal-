#!/usr/bin/env python3
"""Render best-molecule structure grids: Agentic vs DOCKSTRING ML vs Dataset.

Produces:
  scripts/outputs/poster_findings/21_best_f2_structures.png
  scripts/outputs/poster_findings/22_best_qed_pen_structures.png
  scripts/outputs/poster_findings/21b_top3_f2_structures.png
  scripts/outputs/poster_findings/22b_top3_qed_pen_structures.png
  scripts/outputs/poster_findings/best_molecule_comparison.json
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rdkit import Chem, DataStructs
from rdkit.Chem import AllChem, Descriptors, Draw, QED
from rdkit.Chem.Scaffolds import MurckoScaffold

OUT = ROOT / "scripts" / "outputs" / "poster_findings"
OUT.mkdir(parents=True, exist_ok=True)

MW_MAX = 550.0
MOLOPT_METHODS = ("graph_ga", "bo_gp_exact", "selfies_ga", "random_zinc", "bo_gp_exact_ei")
LABEL_AGENTIC = "Agentic"
LABEL_MOLOPT = "DOCKSTRING ML"
LABEL_DATASET = "DOCKSTRING"
# Structure-panel diversity: distinct generic Murcko + pairwise Morgan Tanimoto
# below this cutoff. 0.5 still admits near-scaffold QED analogs (~0.48), so we
# use 0.45 to keep the displayed Agentic top-3 visually distinct.
MAX_TANIMOTO = 0.45
DIVERSE_POOL = 400


def _dedupe_best(rows: list[dict], *, key_fn, score_fn, n: int = 1) -> list[dict]:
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
    return sorted(best.values(), key=score_fn)[:n]


def _morgan_fp(smiles: str):
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    return AllChem.GetMorganFingerprintAsBitVect(mol, 2, nBits=2048)


def _generic_murcko(smiles: str) -> str | None:
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    core = MurckoScaffold.GetScaffoldForMol(mol)
    if core is None or core.GetNumAtoms() == 0:
        return ""
    gen = MurckoScaffold.MakeScaffoldGeneric(core)
    return Chem.MolToSmiles(gen)


def _select_diverse(
    rows: list[dict],
    *,
    key_fn,
    score_fn,
    n: int = 3,
    max_tanimoto: float = MAX_TANIMOTO,
    pool: int = DIVERSE_POOL,
) -> list[dict]:
    """Greedy best-by-score with distinct generic Murcko + pairwise Tanimoto < max_tanimoto.

    Scaffold uniqueness stops near-analog series that still pass a 0.5 Morgan cutoff.
    """
    ranked = _dedupe_best(rows, key_fn=key_fn, score_fn=score_fn, n=pool)
    selected: list[dict] = []
    fps = []
    scaffolds: set[str] = set()
    for row in ranked:
        smi = row["smiles"]
        fp = _morgan_fp(smi)
        scaf = _generic_murcko(smi)
        if fp is None or scaf is None:
            continue
        if scaf in scaffolds:
            continue
        if any(DataStructs.TanimotoSimilarity(fp, prev) >= max_tanimoto for prev in fps):
            continue
        selected.append(row)
        fps.append(fp)
        scaffolds.add(scaf)
        if len(selected) >= n:
            break
    return selected


def _mw_ok(smiles: str) -> bool:
    mol = Chem.MolFromSmiles(smiles)
    return mol is not None and float(Descriptors.MolWt(mol)) <= MW_MAX


def _agentic_f2_rows() -> list[dict]:
    top = json.loads((ROOT / "configs" / "top_molecules_qed.json").read_text(encoding="utf-8"))
    archive = json.loads((ROOT / "data" / "f2_global_backtrack.json").read_text(encoding="utf-8"))
    near = json.loads((ROOT / "data" / "f2_inlimit_near_hits_backtrack.json").read_text(encoding="utf-8"))
    rows = []
    for m in top["molecules"]:
        rows.append(
            {
                "label": LABEL_AGENTIC,
                "smiles": m["smiles"],
                "dock": float(m["docking_score"]),
                "qed": float(m.get("qed")) if m.get("qed") is not None else None,
                "source": "top_molecules_qed",
            }
        )
    for m in archive["members"] + near["members"]:
        rows.append(
            {
                "label": LABEL_AGENTIC,
                "smiles": m["smiles"],
                "dock": float(m["score"]),
                "qed": None,
                "source": "f2_archive",
            }
        )
    return rows


def agentic_f2_best(n: int = 3, *, diverse: bool = False) -> list[dict]:
    rows = _agentic_f2_rows()
    if diverse:
        return _select_diverse(rows, key_fn=lambda r: r["smiles"], score_fn=lambda r: r["dock"], n=n)
    return _dedupe_best(rows, key_fn=lambda r: r["smiles"], score_fn=lambda r: r["dock"], n=n)


def _agentic_qed_pen_rows() -> list[dict]:
    seeds = json.loads((ROOT / "configs" / "seeds-f2-qed-pen.json").read_text(encoding="utf-8"))
    archive = json.loads((ROOT / "data" / "f2_qed_pen_global_backtrack_f.json").read_text(encoding="utf-8"))
    rows = []
    for e in seeds["roles"]["elite"]:
        rows.append(
            {
                "label": LABEL_AGENTIC,
                "smiles": e["smiles"],
                "objective": float(e["objective_score"]),
                "dock": float(e["dock_score"]) if e.get("dock_score") is not None else None,
                "qed": float(e["qed"]) if e.get("qed") is not None else None,
                "source": str(e.get("score_source") or "seeds"),
            }
        )
    for m in archive["members"]:
        rows.append(
            {
                "label": LABEL_AGENTIC,
                "smiles": m["smiles"],
                "objective": float(m["objective_score"]),
                "dock": float(m["raw_docking_score"]) if m.get("raw_docking_score") is not None else None,
                "qed": float(m["qed"]) if m.get("qed") is not None else None,
                "source": "qed_pen_archive",
            }
        )
    return rows


def agentic_qed_pen_best(n: int = 3, *, diverse: bool = False) -> list[dict]:
    rows = _agentic_qed_pen_rows()
    if diverse:
        return _select_diverse(rows, key_fn=lambda r: r["smiles"], score_fn=lambda r: r["objective"], n=n)
    return _dedupe_best(rows, key_fn=lambda r: r["smiles"], score_fn=lambda r: r["objective"], n=n)


def _molopt_f2_rows() -> list[dict]:
    rows = []
    official = ROOT / "official_results" / "molopt"
    for method in MOLOPT_METHODS:
        base = official / method / "F2"
        if not base.exists():
            continue
        for trial in sorted(base.glob("trial-*.json")):
            data = json.loads(trial.read_text(encoding="utf-8"))
            smiles = data.get("new_smiles") or []
            raw = data.get("raw_scores") or []
            for i, entry in enumerate(raw):
                if not isinstance(entry, dict) or entry.get("F2") is None:
                    continue
                smi = smiles[i] if i < len(smiles) else None
                if not smi or not _mw_ok(smi):
                    continue
                rows.append(
                    {
                        "label": LABEL_MOLOPT,
                        "smiles": smi,
                        "dock": float(entry["F2"]),
                        "qed": None,
                        "source": f"{method}/{trial.name}",
                    }
                )
    if not rows:
        for trial in sorted(ROOT.glob("trial-*.json")):
            data = json.loads(trial.read_text(encoding="utf-8"))
            smiles = data.get("new_smiles") or []
            raw = data.get("raw_scores") or []
            for i, entry in enumerate(raw):
                if not isinstance(entry, dict) or entry.get("F2") is None:
                    continue
                smi = smiles[i] if i < len(smiles) else None
                if not smi or not _mw_ok(smi):
                    continue
                rows.append(
                    {
                        "label": LABEL_MOLOPT,
                        "smiles": smi,
                        "dock": float(entry["F2"]),
                        "qed": None,
                        "source": trial.name,
                    }
                )
    return rows


def molopt_f2_best(n: int = 3, *, diverse: bool = False) -> list[dict]:
    rows = _molopt_f2_rows()
    if diverse:
        return _select_diverse(rows, key_fn=lambda r: r["smiles"], score_fn=lambda r: r["dock"], n=n)
    return _dedupe_best(rows, key_fn=lambda r: r["smiles"], score_fn=lambda r: r["dock"], n=n)


def _molopt_qed_pen_rows() -> list[dict]:
    rows = []
    official = ROOT / "official_results" / "molopt"
    for method in MOLOPT_METHODS:
        base = official / method / "F2_qed-pen-v3"
        if not base.exists():
            continue
        for trial in sorted(base.glob("trial-*.json")):
            data = json.loads(trial.read_text(encoding="utf-8"))
            smiles = data.get("new_smiles") or []
            raw = data.get("raw_scores") or []
            scores = data.get("scores") or []
            for i, smi in enumerate(smiles):
                if not smi or not _mw_ok(smi):
                    continue
                obj = None
                dock = None
                qed = None
                if i < len(raw) and isinstance(raw[i], dict) and raw[i].get("F2") is not None and raw[i].get("QED") is not None:
                    dock = float(raw[i]["F2"])
                    qed = float(raw[i]["QED"])
                    obj = dock + 10.0 * (1.0 - qed)
                elif i < len(scores) and isinstance(scores[i], (int, float)):
                    obj = -float(scores[i])
                if obj is None:
                    continue
                rows.append(
                    {
                        "label": LABEL_MOLOPT,
                        "smiles": smi,
                        "objective": obj,
                        "dock": dock,
                        "qed": qed,
                        "source": f"{method}/{trial.name}",
                    }
                )
    return rows


def molopt_qed_pen_best(n: int = 3, *, diverse: bool = False) -> list[dict]:
    rows = _molopt_qed_pen_rows()
    if diverse:
        return _select_diverse(rows, key_fn=lambda r: r["smiles"], score_fn=lambda r: r["objective"], n=n)
    return _dedupe_best(rows, key_fn=lambda r: r["smiles"], score_fn=lambda r: r["objective"], n=n)


def _dataset_f2_rows() -> list[dict]:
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
                dock = float(parts[f2_i])
            except ValueError:
                continue
            smi = parts[smi_i]
            if not smi or not _mw_ok(smi):
                continue
            rows.append(
                {
                    "label": LABEL_DATASET,
                    "smiles": smi,
                    "dock": dock,
                    "qed": None,
                    "source": "dataset",
                }
            )
    return rows


def dataset_f2_best(n: int = 3, *, diverse: bool = False) -> list[dict]:
    rows = _dataset_f2_rows()
    if diverse:
        return _select_diverse(rows, key_fn=lambda r: r["smiles"], score_fn=lambda r: r["dock"], n=n)
    return _dedupe_best(rows, key_fn=lambda r: r["smiles"], score_fn=lambda r: r["dock"], n=n)


def _dataset_qed_pen_rows() -> list[dict]:
    path = ROOT / "data" / "dockstring-dataset.tsv"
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
                dock = float(parts[f2_i])
            except ValueError:
                continue
            candidates.append((dock, parts[smi_i]))
    candidates.sort(key=lambda t: t[0])
    rows = []
    for dock, smi in candidates[:8000]:
        if not _mw_ok(smi):
            continue
        mol = Chem.MolFromSmiles(smi)
        if mol is None:
            continue
        try:
            qed = float(QED.qed(mol))
        except Exception:
            continue
        rows.append(
            {
                "label": LABEL_DATASET,
                "smiles": smi,
                "dock": dock,
                "qed": qed,
                "objective": dock + 10.0 * (1.0 - qed),
                "source": "dataset",
            }
        )
    return rows


def dataset_qed_pen_best(n: int = 3, *, diverse: bool = False) -> list[dict]:
    rows = _dataset_qed_pen_rows()
    if diverse:
        return _select_diverse(rows, key_fn=lambda r: r["smiles"], score_fn=lambda r: r["objective"], n=n)
    return _dedupe_best(rows, key_fn=lambda r: r["smiles"], score_fn=lambda r: r["objective"], n=n)


def _prep_mol(smiles: str):
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    AllChem.Compute2DCoords(mol)
    return mol


def _legend_f2(row: dict) -> str:
    qed = row.get("qed")
    qed_s = f"  QED={qed:.2f}" if isinstance(qed, (int, float)) else ""
    return f"{row['label']}\nF2={row['dock']:.1f}{qed_s}"


def _legend_qed(row: dict) -> str:
    dock = row.get("dock")
    qed = row.get("qed")
    dock_s = f"  F2={dock:.1f}" if isinstance(dock, (int, float)) else ""
    qed_s = f"  QED={qed:.2f}" if isinstance(qed, (int, float)) else ""
    return f"{row['label']}\nf={row['objective']:.2f}{dock_s}{qed_s}"


def _save_titled(img, path: Path, title: str) -> None:
    try:
        from PIL import Image, ImageDraw, ImageFont

        pad_top = 44
        canvas = Image.new("RGB", (img.width, img.height + pad_top), "white")
        canvas.paste(img, (0, pad_top))
        draw = ImageDraw.Draw(canvas)
        try:
            font = ImageFont.truetype("DejaVuSans.ttf", 22)
        except Exception:
            font = ImageFont.load_default()
        draw.text((16, 12), title, fill="#083058", font=font)
        canvas.save(path, dpi=(300, 300))
    except Exception:
        img.save(path)
    print("wrote", path)


def render_row(rows: list[dict], *, legend_fn, path: Path, title: str) -> Path:
    mols = []
    legends = []
    for row in rows:
        mol = _prep_mol(row["smiles"])
        if mol is None:
            continue
        mols.append(mol)
        legends.append(legend_fn(row))
    img = Draw.MolsToGridImage(
        mols,
        molsPerRow=len(mols),
        subImgSize=(420, 340),
        legends=legends,
        useSVG=False,
    )
    _save_titled(img, path, title)
    return path


def render_top3(groups: dict[str, list[dict]], *, legend_fn, path: Path, title: str) -> None:
    order = ["agentic", "molopt", "dockstring"]
    mols, legends = [], []
    for src in order:
        for row in groups[src]:
            mol = _prep_mol(row["smiles"])
            if mol is None:
                continue
            mols.append(mol)
            legends.append(legend_fn(row))
    img = Draw.MolsToGridImage(mols, molsPerRow=3, subImgSize=(360, 300), legends=legends)
    _save_titled(img, path, title)


def main() -> None:
    f2_rows = [
        agentic_f2_best(1)[0],
        molopt_f2_best(1)[0],
        dataset_f2_best(1)[0],
    ]
    qed_rows = [
        agentic_qed_pen_best(1)[0],
        molopt_qed_pen_best(1)[0],
        dataset_qed_pen_best(1)[0],
    ]

    f2_top3 = {
        "agentic": agentic_f2_best(3, diverse=True),
        "molopt": molopt_f2_best(3, diverse=True),
        "dockstring": dataset_f2_best(3, diverse=True),
    }
    qed_top3 = {
        "agentic": agentic_qed_pen_best(3, diverse=True),
        "molopt": molopt_qed_pen_best(3, diverse=True),
        "dockstring": dataset_qed_pen_best(3, diverse=True),
    }

    render_row(
        f2_rows,
        legend_fn=_legend_f2,
        path=OUT / "21_best_f2_structures.png",
        title="Best F2 Docking Hits Across Methods",
    )
    render_row(
        qed_rows,
        legend_fn=_legend_qed,
        path=OUT / "22_best_qed_pen_structures.png",
        title="Best QED-Constrained F2 Hits Across Methods",
    )

    render_top3(
        f2_top3,
        legend_fn=_legend_f2,
        path=OUT / "21b_top3_f2_structures.png",
        title=f"Diverse Top-3 F2 Hits (distinct Murcko + Tanimoto < {MAX_TANIMOTO})",
    )
    render_top3(
        qed_top3,
        legend_fn=_legend_qed,
        path=OUT / "22b_top3_qed_pen_structures.png",
        title=f"Diverse Top-3 QED-pen Hits (distinct Murcko + Tanimoto < {MAX_TANIMOTO})",
    )

    payload = {
        "f2_best": f2_rows,
        "qed_pen_best": qed_rows,
        "f2_top3": f2_top3,
        "qed_pen_top3": qed_top3,
        "selection": {
            "diverse_top3_max_tanimoto": MAX_TANIMOTO,
            "diverse_top3_require_distinct_generic_murcko": True,
            "labels": {
                "agentic": LABEL_AGENTIC,
                "molopt": LABEL_MOLOPT,
                "dockstring": LABEL_DATASET,
            },
        },
    }
    (OUT / "best_molecule_comparison.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print("wrote", OUT / "best_molecule_comparison.json")
    for row in f2_rows:
        print("F2", row["label"], row["dock"], row["smiles"][:70])
    for row in qed_rows:
        print("QED", row["label"], row["objective"], row["smiles"][:70])
    for name, groups in (("F2 top3", f2_top3), ("QED top3", qed_top3)):
        print(name)
        for src, rows in groups.items():
            print(f"  {src}: {len(rows)} selected")
            for row in rows:
                score = row["objective"] if "objective" in row else row.get("dock")
                print(f"    {row['label']}  {score}  {row['smiles'][:60]}")


if __name__ == "__main__":
    main()
