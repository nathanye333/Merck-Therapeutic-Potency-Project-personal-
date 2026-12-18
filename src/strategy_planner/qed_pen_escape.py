"""f2_qed_pen escape rails: polish window, best-f pin, QED recovery.

When the campaign minimizes f = F2 + 10*(1-QED), raw-dock Phase B / lineage
counts mislead the strategist into grinding −13.x docks while f sits far above
soft_threshold. These helpers keep polish, focus, and recovery on **f**.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

QED_RECOVERY_FILE = "qed_recovery.json"
DEFAULT_POLISH_ROUNDS = 6
DEFAULT_BEST_F_PIN_RSI = 12
DEFAULT_RECOVERY_TTL = 3
DEFAULT_QED_WEIGHT = 10.0

DOCK_POLISH_LABEL = "incubate:dock_polish"
QED_POTENCY_LABEL = "incubate:qed_potency"

POLISH_INSTRUCTION = (
    "f2-qed-pen polish: THIS parent is the current best-f. Prefer enum_edits / "
    "aza_scan / halo_migrate / modest BRICS to raise QED while holding raw F2; "
    "do not hop scaffolds or chase greasy dock-only wins that raise f."
)

RECOVERY_INSTRUCTION = (
    "f2-qed-pen QED recovery: a recent hop improved raw F2 but worsened f. "
    "Keep this chemotype; strip grease / tune heteroatoms / halogens to recover "
    "QED without giving back the docking gain."
)


def _qed(smiles: str | None) -> float | None:
    if not smiles:
        return None
    try:
        from rdkit.Chem import MolFromSmiles, QED

        mol = MolFromSmiles(smiles)
        return float(QED.qed(mol)) if mol is not None else None
    except Exception:
        return None


def _murcko(smiles: str | None) -> str | None:
    if not smiles:
        return None
    try:
        from rdkit import Chem
        from rdkit.Chem.Scaffolds import MurckoScaffold

        mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            return None
        return MurckoScaffold.MurckoScaffoldSmiles(mol=mol)
    except Exception:
        return None


def raw_dock_from_f(
    f: float | None,
    smiles: str | None,
    *,
    weight: float = DEFAULT_QED_WEIGHT,
) -> float | None:
    if f is None:
        return None
    q = _qed(smiles)
    if q is None:
        return float(f)
    return float(f) - float(weight) * (1.0 - float(q))


def is_dock_up_f_down(
    *,
    parent_smiles: str,
    parent_f: float | None,
    best_child_dock: float | None,
    best_child_f: float | None,
    weight: float = DEFAULT_QED_WEIGHT,
    dock_eps: float = 0.1,
    f_eps: float = 0.05,
) -> bool:
    """True when child raw dock beat parent but child f is worse (minimize)."""
    if parent_f is None or best_child_dock is None or best_child_f is None:
        return False
    parent_dock = raw_dock_from_f(parent_f, parent_smiles, weight=weight)
    if parent_dock is None:
        return False
    return (
        float(best_child_dock) < float(parent_dock) - float(dock_eps)
        and float(best_child_f) > float(parent_f) + float(f_eps)
    )


def load_qed_recovery(run_dir: Path | str | None) -> dict[str, Any]:
    if run_dir is None:
        return {"parents": []}
    path = Path(run_dir) / QED_RECOVERY_FILE
    if not path.is_file():
        return {"parents": []}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return {"parents": []}
    if not isinstance(payload, dict):
        return {"parents": []}
    parents = payload.get("parents")
    if not isinstance(parents, list):
        return {"parents": []}
    clean: list[dict[str, Any]] = []
    for row in parents:
        if not isinstance(row, dict):
            continue
        smi = row.get("smiles")
        if not isinstance(smi, str) or not smi:
            continue
        try:
            ttl = int(row.get("ttl") or 0)
        except (TypeError, ValueError):
            ttl = 0
        if ttl < 1:
            continue
        clean.append(
            {
                "smiles": smi,
                "ttl": ttl,
                "reason": str(row.get("reason") or "dock_up_f_down"),
                "murcko": row.get("murcko"),
            }
        )
    return {"parents": clean}


def save_qed_recovery(run_dir: Path | str, payload: Mapping[str, Any]) -> None:
    path = Path(run_dir) / QED_RECOVERY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(payload), indent=2) + "\n", encoding="utf-8")


def tick_qed_recovery(run_dir: Path | str | None) -> dict[str, Any]:
    """Decrement TTL at the start of a planning round; drop expired rows."""
    state = load_qed_recovery(run_dir)
    parents = []
    for row in state.get("parents") or []:
        try:
            ttl = int(row.get("ttl") or 0) - 1
        except (TypeError, ValueError):
            ttl = 0
        if ttl < 1:
            continue
        parents.append({**row, "ttl": ttl})
    out = {"parents": parents}
    if run_dir is not None:
        save_qed_recovery(run_dir, out)
    return out


def upsert_qed_recovery_parents(
    run_dir: Path | str | None,
    parents: Sequence[str],
    *,
    ttl: int = DEFAULT_RECOVERY_TTL,
    reason: str = "dock_up_f_down",
) -> dict[str, Any]:
    """Merge new recovery parents (refresh TTL) into the sticky state file."""
    if run_dir is None:
        return {"parents": []}
    state = load_qed_recovery(run_dir)
    by_smi = {
        str(r["smiles"]): dict(r)
        for r in (state.get("parents") or [])
        if isinstance(r, dict) and r.get("smiles")
    }
    for smi in parents:
        if not isinstance(smi, str) or not smi:
            continue
        by_smi[smi] = {
            "smiles": smi,
            "ttl": max(1, int(ttl)),
            "reason": reason,
            "murcko": _murcko(smi),
        }
    out = {"parents": list(by_smi.values())}
    save_qed_recovery(run_dir, out)
    return out


def update_qed_recovery_from_outcomes(
    run_dir: Path | str | None,
    parent_outcomes: Sequence[Mapping[str, Any]] | None,
    *,
    parent_f_lookup: Mapping[str, float] | None = None,
    ttl: int = DEFAULT_RECOVERY_TTL,
    weight: float = DEFAULT_QED_WEIGHT,
) -> list[str]:
    """Scan closed parent outcomes; sticky-queue dock↑/f↓ parents for recovery."""
    if run_dir is None or not parent_outcomes:
        return []
    flagged: list[str] = []
    lookup = parent_f_lookup or {}
    for row in parent_outcomes:
        if not isinstance(row, Mapping):
            continue
        parent = row.get("parent")
        if not isinstance(parent, str) or not parent:
            continue
        parent_f = row.get("parent_f")
        if parent_f is None:
            parent_f = lookup.get(parent)
        try:
            parent_f_f = float(parent_f) if parent_f is not None else None
        except (TypeError, ValueError):
            parent_f_f = None
        try:
            child_dock = (
                float(row["best_child_dock"])
                if row.get("best_child_dock") is not None
                else None
            )
        except (TypeError, ValueError):
            child_dock = None
        try:
            child_f = (
                float(row["best_child_f"])
                if row.get("best_child_f") is not None
                else None
            )
        except (TypeError, ValueError):
            child_f = None
        if is_dock_up_f_down(
            parent_smiles=parent,
            parent_f=parent_f_f,
            best_child_dock=child_dock,
            best_child_f=child_f,
            weight=weight,
        ):
            flagged.append(parent)
    if flagged:
        upsert_qed_recovery_parents(run_dir, flagged, ttl=ttl)
    return flagged


def best_f_elite(elites: Sequence[Any] | None) -> Any | None:
    """Elite with best (lowest) campaign objective score."""
    best = None
    best_score = None
    for elite in elites or []:
        dock = getattr(elite, "dock", None)
        smi = getattr(elite, "smiles", None)
        if dock is None or not smi:
            continue
        try:
            score = float(dock)
        except (TypeError, ValueError):
            continue
        if best_score is None or score < best_score:
            best_score = score
            best = elite
    return best


def lineage_objective_score(row: Mapping[str, Any] | None) -> float | None:
    """Prefer best_score (f) when lineage rollup is objective-aware."""
    if not isinstance(row, Mapping):
        return None
    for key in ("best_score", "best_f", "best_dock"):
        val = row.get(key)
        if type(val) in (int, float):
            return float(val)
    return None


def count_lineages_le_objective(
    summary: Mapping[str, Any] | None,
    *,
    threshold: float,
) -> int:
    """Count lineages with objective best_score (fallback best_dock) ≤ threshold."""
    if not isinstance(summary, Mapping):
        return 0
    # Prefer precomputed key when thresholds match soft −12.5.
    if abs(float(threshold) - (-12.5)) < 1e-9:
        n = summary.get("n_lineages_le_12_5")
        if isinstance(n, int):
            return n
    n = 0
    for row in summary.get("lineages") or []:
        score = lineage_objective_score(row if isinstance(row, Mapping) else None)
        if score is not None and score <= float(threshold):
            n += 1
    return n
