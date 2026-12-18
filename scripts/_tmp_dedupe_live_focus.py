#!/usr/bin/env python3
from __future__ import annotations

import json
import shutil
from pathlib import Path

from rdkit import Chem

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / "configs/seeds-f2-qed-pen-live-focus.json"


def connectivity_key(smi: str) -> str | None:
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return None
    # Drop stereo for scaffold de-dup so racemic/stereo don't both occupy elite slots.
    Chem.RemoveStereochemistry(mol)
    return Chem.MolToInchiKey(mol)


def stereo_count(smi: str) -> int:
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return 0
    return len(Chem.FindMolChiralCenters(mol, includeUnassigned=True))


def main() -> int:
    payload = json.loads(LIVE.read_text(encoding="utf-8"))
    elites = payload["roles"]["elite"]
    best: dict[str, dict] = {}
    for row in elites:
        smi = row.get("smiles") or ""
        key = connectivity_key(smi)
        if not key:
            continue
        prev = best.get(key)
        if prev is None:
            best[key] = row
            continue
        # Prefer better objective; tie-break toward defined stereo.
        try:
            s_new, s_old = float(row["score"]), float(prev["score"])
        except (TypeError, ValueError, KeyError):
            continue
        if s_new < s_old - 1e-9:
            best[key] = row
        elif abs(s_new - s_old) <= 1e-9 and stereo_count(smi) > stereo_count(
            prev.get("smiles") or ""
        ):
            best[key] = row
    focus = sorted(best.values(), key=lambda r: float(r["score"]))[:8]
    backup = LIVE.with_suffix(LIVE.suffix + ".bak_dedupe")
    shutil.copy2(LIVE, backup)
    payload["roles"]["elite"] = focus
    payload.setdefault("warnings", []).append(
        f"Deduped live-focus by connectivity InChIKey; n={len(focus)}."
    )
    LIVE.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print("n", len(focus), "backup", backup)
    for r in focus:
        print(f"  {float(r['score']):.4f} {r.get('smiles','')[:65]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
