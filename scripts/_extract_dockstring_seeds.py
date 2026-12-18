#!/usr/bin/env python3
"""Extract dockstring_dataset-only roles from live-focus seeds (no MolOpt/live gifts)."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "configs" / "seeds-f2-qed-pen-live-focus.json"
OUT = ROOT / "configs" / "seeds-f2-qed-pen-dockstring-only.json"


def main() -> int:
    raw = json.loads(SRC.read_text(encoding="utf-8"))
    roles = raw.get("roles") or {}
    elite = [
        r
        for r in (roles.get("elite") or [])
        if str(r.get("score_source") or "").startswith("dockstring_dataset")
    ]
    diverse = [
        r
        for r in (roles.get("diverse") or [])
        if str(r.get("score_source") or "").startswith("dockstring_dataset")
    ]
    if not elite:
        raise SystemExit("no dockstring_dataset elites found in live-focus")
    out = {
        "schema_version": raw.get("schema_version", 1),
        "target": raw.get("target", "F2"),
        "docking_seed": raw.get("docking_seed", 974528263),
        "objective": raw.get("objective", "minimize F2 + 10*(1-QED)"),
        "optimization_metric": raw.get("optimization_metric"),
        "roles": {"elite": elite, "diverse": diverse},
        "parameters": {
            **(raw.get("parameters") or {}),
            "n_elite": len(elite),
            "n_diverse": len(diverse),
            "source": "extracted_dockstring_dataset_from_live_focus",
            "excluded": "molopt_parent_sar_live_run_elites",
        },
        "notes": [
            "Ablation seeds: original dockstring_dataset entries only.",
            "No MolOpt / parent_sar / live-run gift lineages.",
        ],
    }
    OUT.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    objs = sorted(
        float(r.get("objective_score", r.get("score")))
        for r in elite
        if r.get("objective_score") is not None or r.get("score") is not None
    )
    print(f"wrote {OUT}")
    print(f"elite={len(elite)} diverse={len(diverse)} best_obj={objs[0]:.3f}")
    for r in elite[:5]:
        print(
            f"  obj={float(r.get('objective_score', r.get('score'))):.3f} "
            f"qed={r.get('qed')} {str(r.get('smiles'))[:60]}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
