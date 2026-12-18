"""Detect exhausted peak SAR neighborhoods and LLM duplicate starvation.

When the live archive champion's Me/F grow sites are all excluded, continued
grind is wasted — force escape/reseed and prefer richer edits (aza/halo) or hops.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


def _mol_id(smiles: str) -> str:
    """Match ``workflow_controller.controller.molecule_id`` without importing it."""
    payload = json.dumps(smiles, allow_nan=False, sort_keys=True)
    return "mol_" + hashlib.sha256(payload.encode()).hexdigest()[:24]


def _canon(smiles: str) -> str | None:
    try:
        from rdkit import Chem

        mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            return None
        return Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
    except Exception:
        return None


def direct_grows_exhausted(
    champion_smiles: str | None,
    exclude_smiles: list[str] | set[str] | None,
    *,
    max_mw: float = 2000.0,
    max_ha: int = 150,
    max_rot: int = 50,
) -> bool:
    """True when every Me/F grow of the champion is already known/excluded."""
    if not isinstance(champion_smiles, str) or not champion_smiles.strip():
        return False
    try:
        from strategy_planner.enum_edits import enumerate_grows_for_parent
    except Exception:
        return False
    exclude = set()
    for raw in exclude_smiles or []:
        if not isinstance(raw, str) or not raw.strip():
            continue
        c = _canon(raw.strip())
        exclude.add(c or raw.strip())
    try:
        grows = enumerate_grows_for_parent(
            champion_smiles.strip(),
            max_mw=float(max_mw),
            max_ha=int(max_ha),
            max_rot=int(max_rot),
            include_f=True,
        )
    except Exception:
        return False
    if not grows:
        # No Me/F grow sites (e.g. non-aromatic test parents) → not "exhausted".
        return False
    for child in grows:
        smi = getattr(child, "smiles", None)
        if isinstance(smi, str) and smi and smi not in exclude:
            return False
    return True


def champion_llm_novelty_starved(
    prev_dir: Path | None,
    champion_smiles: str | None,
    *,
    min_proposals: int = 3,
    max_eligible: int = 0,
) -> bool:
    """True when prior-round peak-parent LLM/tool proposals were almost all duplicates.

    Uses ``candidates.json`` rows whose ``proposal.parent_id`` matches the champion.
    """
    if prev_dir is None or not isinstance(champion_smiles, str) or not champion_smiles.strip():
        return False
    path = Path(prev_dir) / "candidates.json"
    if not path.is_file():
        return False
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return False
    if not isinstance(rows, list):
        return False
    champ_id = _mol_id(champion_smiles.strip())
    n_prop = 0
    n_elig = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        prop = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
        parent_id = prop.get("parent_id")
        parent_ids = prop.get("parent_ids") if isinstance(prop.get("parent_ids"), list) else []
        if parent_id != champ_id and champ_id not in parent_ids:
            continue
        # Skip exact champion copy.
        if row.get("canonical_smiles") == champion_smiles.strip():
            continue
        n_prop += 1
        if row.get("eligible") is True or row.get("status") == "eligible":
            n_elig += 1
    if n_prop < int(min_proposals):
        return False
    return n_elig <= int(max_eligible)


def run_best_smiles(elite_pool: list[Any] | None) -> str | None:
    """Minimize dock among elites with a SMILES."""
    best: tuple[float, str] | None = None
    for elite in elite_pool or []:
        smi = getattr(elite, "smiles", None)
        if not isinstance(smi, str) or not smi:
            continue
        dock = getattr(elite, "dock", None)
        try:
            score = float(dock)
        except (TypeError, ValueError):
            continue
        if best is None or score < best[0]:
            best = (score, smi)
    return best[1] if best else None


def _ingest_known_file(path: Path, out: set[str]) -> None:
    if not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return
    if path.name == "elites.json" and isinstance(payload, dict):
        for member in payload.get("members") or []:
            if isinstance(member, dict) and isinstance(member.get("smiles"), str):
                c = _canon(member["smiles"])
                if c:
                    out.add(c)
        return
    rows = payload if isinstance(payload, list) else []
    for row in rows:
        if not isinstance(row, dict):
            continue
        smi = row.get("canonical_smiles") or row.get("smiles")
        if isinstance(smi, str):
            c = _canon(smi)
            if c:
                out.add(c)


def load_exclude_approx(run_dir: Path | None, prev_dir: Path | None) -> set[str]:
    """Best-effort known-SMILES set for depletion checks (candidates + elites)."""
    out: set[str] = set()
    roots: list[Path] = []
    if prev_dir is not None:
        roots.append(Path(prev_dir))
    if run_dir is not None:
        rd = Path(run_dir)
        roots.append(rd)
        # Prior rounds under the run (exclude can be huge; cap to last 12).
        round_dirs = sorted(
            [p for p in rd.iterdir() if p.is_dir() and p.name.startswith("round_")],
            key=lambda p: int(p.name.split("_")[1]) if "_" in p.name else 0,
        )
        roots.extend(round_dirs[-12:])
    seen_roots: set[Path] = set()
    for root in roots:
        root = Path(root)
        if root in seen_roots:
            continue
        seen_roots.add(root)
        _ingest_known_file(root / "candidates.json", out)
        _ingest_known_file(root / "elites.json", out)
    return out
