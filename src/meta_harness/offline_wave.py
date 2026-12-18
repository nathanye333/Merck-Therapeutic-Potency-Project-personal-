"""Named offline waves for near-threshold LE gaps (HA37 contract, net-HA0, open-ring).

Meta may only *select* a recipe + dock budget. Chemistry operators and parents are
coded here so the LLM cannot invent illegal SMARTS or break load_config schemas.

HA37 "stronger ops" are RDKit transforms (nobridge CH2 delete, keep-Me+3F guards),
not prompt text — demethyl / F-strip children are rejected on that recipe.
"""

from __future__ import annotations

import hashlib
import json
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Sequence

DEFAULT_DOCK_SEED = 974528263
DEFAULT_TARGET = "F2"
DEFAULT_PROMOTE_THRESHOLD = -15.2
MAX_MW = 500.0
MAX_HA = 36
MAX_ROT = 8
WAVE_HASH_FILENAME = "wave_queue_hashes.jsonl"

RECIPE_NAMES = frozenset({
    "ha37_contract",
    "cl_pyridazine_net_ha0",
    "open_ring_tighten",
    "all_gaps",
    "qed_pen_local_sar",
    "qed_pen_scaffold_escape",
})

WaveRecipeName = Literal[
    "ha37_contract",
    "cl_pyridazine_net_ha0",
    "open_ring_tighten",
    "all_gaps",
    "qed_pen_local_sar",
    "qed_pen_scaffold_escape",
]

# QED-pen molecules are larger than the LE HA36 set; match team QED-pen limits.
QED_PEN_MAX_MW = 2000.0
QED_PEN_MAX_HA = 150
QED_PEN_MAX_ROT = 50
DEFAULT_QED_PEN_PROMOTE = -12.0
QED_PEN_RECIPES = frozenset({"qed_pen_local_sar", "qed_pen_scaffold_escape"})
QED_PEN_ESCAPE_RECIPES = frozenset({"qed_pen_scaffold_escape"})

# Curated illegal HA37 parents (MeF / PhF + halo-naph + vinylF / Me-diene).
# Used only as shrink/contract sources — children must land HA≤36.
_HA37_PARENTS: list[dict[str, Any]] = [
    {
        "smiles": "Cc1nc(F)ccc1-c1nc(=O)n2oc(-c3c4c(cc5ccc(F)cc35)C3=C(C4)C=C(F)C=CC3)nn12",
        "score": -15.5,
        "tag": "ha37_mef_fnaph_vinylf",
        "allow_oversize_parent": True,
    },
    {
        "smiles": "Cc1nc(F)ccc1-c1nc(=O)n2oc(-c3c4c(cc5ccc(F)cc35)C3=C(C4)C=CC=C(F)C3)nn12",
        "score": -15.5,
        "tag": "ha37_mef_fnaph_vinylf_alt",
        "allow_oversize_parent": True,
    },
    {
        "smiles": "Cc1nc(F)ccc1-c1nc(=O)n2oc(-c3c4c(cc5ccc(F)cc35)C3=C(C4)C(C)=CC=CC3)nn12",
        "score": -15.5,
        "tag": "ha37_mef_fnaph_mediene",
        "allow_oversize_parent": True,
    },
    {
        "smiles": "Cc1cc(F)ccc1-c1nc(=O)n2oc(-c3c4c(cc5ccc(F)cc35)C3=C(C4)C=C(F)C=CC3)nn12",
        "score": -15.5,
        "tag": "ha37_phf_fnaph_vinylf",
        "allow_oversize_parent": True,
    },
]

# In-limit −15.3 / −15.2 parents for net-HA0 and open-ring recipes.
_CL_PYRIDAZINE_PARENTS: list[dict[str, Any]] = [
    {
        # Assigned stereo of HIT_le153 (unspecified redocked −14.7); still the Cl tip lineage.
        "smiles": "C[C@@H]1C=CC=CC2=C1Cc1c2cc2ccccc2c1-c1nn2c(-c3ccc(Cl)nc3F)nc(=O)n2o1",
        "score": -14.7,
        "tag": "cl_pyridazine_stereo",
    },
    {
        "smiles": "Cc1ccc2cc3c(c(-c4nn5c(-c6ccc(Cl)nc6F)nc(=O)n5o4)c2c1)CC1=C3C=CC=C(F)C1",
        "score": -15.1,
        "tag": "cl_pyridazine_menaph_ringf",
    },
    {
        "smiles": "Cc1ccc2cc3c(c(-c4nn5c(-c6ncccc6F)nc(=O)n5o4)c2c1)CC1=C3C=CC=C(F)C1",
        "score": -15.3,
        "tag": "of_pyr_menaph_ringf",
    },
    {
        "smiles": "Cc1ccc2cc3c(c(-c4nn5c(-c6ccccc6F)nc(=O)n5o4)c2c1)CC1=C3C=CC=C(F)C1",
        "score": -15.3,
        "tag": "of_ph_menaph_ringf",
    },
]

_OPEN_RING_PARENTS: list[dict[str, Any]] = [
    {
        "smiles": "C=CC=C(F)CCCc1ccc2ccc(F)cc2c1-c1nn2c(-c3ccc(F)nc3C)nc(=O)n2o1",
        "score": -15.2,
        "tag": "open_ring_mef_fnaph_vinylf",
    },
    {
        "smiles": "Cc1nc(F)ccc1-c1nc(=O)n2oc(-c3c4c(cc5ccccc35)C3=C(C4)[C@@H](C)C=CC=C3)nn12",
        "score": -15.2,
        "tag": "stereo_mef_mediene",
    },
    {
        "smiles": "Cc1cc(F)ccc1-c1nc(=O)n2oc(-c3c4c(cc5ccccc35)C3=C(C4)[C@@H](C)C=CC=C3)nn12",
        "score": -15.2,
        "tag": "stereo_phf_mediene",
    },
    {
        "smiles": "Cc1ccc2cc3c(c(-c4nn5c(-c6cnccc6F)nc(=O)n5o4)c2c1)CC1=C3C=CC=C(F)C1",
        "score": -15.2,
        "tag": "menaph_ringf",
    },
]

WAVE_SPEC_KEYS = frozenset({
    "recipe",
    "dock_budget",
    "max_depth",
    "workers",
    "promote_threshold",
    "min_shared_contacts",
    "chemprop_pool",
    "seed",
    "target",
    "dry_run",
    "parents_file",
    "parents",  # meta-selected SMILES for qed_pen_local_sar
    "score_metric",  # docking | f2_qed_pen
    "force",  # bypass queue-hash dedup
    "use_chemprop",  # rank expand pool before cutting to dock_budget
    "write_pose_reports",  # ProLIF after each dock (off by default; slow)
})


@dataclass(frozen=True)
class RecipeSpec:
    name: str
    parents: tuple[dict[str, Any], ...]
    modes: frozenset[str]
    require_net_ha0: bool = False
    allow_oversize_parents: bool = False
    ban_grow_me: bool = False
    ban_ring_close_ha37: bool = False
    # HA37: reject demethyl / F-strip; keep Me + all fluorines while contracting.
    keep_me_and_fluorines: bool = False


RECIPES: dict[str, RecipeSpec] = {
    "ha37_contract": RecipeSpec(
        name="ha37_contract",
        parents=tuple(_HA37_PARENTS),
        # nobridge = coded CH2 bridge delete (not LLM prompt); shrink kept but filtered.
        modes=frozenset({"nobridge", "shrink", "contract_swap"}),
        allow_oversize_parents=True,
        ban_grow_me=True,
        keep_me_and_fluorines=True,
    ),
    "cl_pyridazine_net_ha0": RecipeSpec(
        name="cl_pyridazine_net_ha0",
        parents=tuple(_CL_PYRIDAZINE_PARENTS),
        modes=frozenset({"aza", "f_migrate", "halogen_swap", "brics"}),
        require_net_ha0=True,
        ban_grow_me=True,
    ),
    "open_ring_tighten": RecipeSpec(
        name="open_ring_tighten",
        parents=tuple(_OPEN_RING_PARENTS),
        modes=frozenset({"halogen_swap", "f_migrate", "grow_f", "aza"}),
        ban_grow_me=True,
        ban_ring_close_ha37=True,
    ),
    # Parents come from meta (`wave.parents` / parents_file), not hardcoded LE tips.
    "qed_pen_local_sar": RecipeSpec(
        name="qed_pen_local_sar",
        parents=tuple(),
        modes=frozenset({"grow_me", "grow_f", "aza", "halogen_swap", "f_migrate"}),
        ban_grow_me=False,
    ),
    # Distant chemotype parents for scaffold escape (not leader Murcko local SAR).
    "qed_pen_scaffold_escape": RecipeSpec(
        name="qed_pen_scaffold_escape",
        parents=tuple(),
        modes=frozenset({"aza", "halogen_swap", "f_migrate", "grow_f", "brics"}),
        ban_grow_me=True,
    ),
}


def _require_int(value: Any, path: str, *, min_value: int, max_value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{path} must be an integer")
    if value < min_value or value > max_value:
        raise ValueError(f"{path} must be in [{min_value}, {max_value}]")
    return value


def _require_number(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{path} must be a number")
    return float(value)


def validate_wave_spec(wave: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate / normalize the meta ``wave`` object. Raises ValueError on bad schema."""
    if wave is None:
        raise ValueError("wave is required for decision=offline_wave")
    if not isinstance(wave, Mapping):
        raise ValueError("wave must be an object")
    unknown = set(wave) - WAVE_SPEC_KEYS
    if unknown:
        raise ValueError(f"Unknown wave keys: {sorted(unknown)}")

    recipe = wave.get("recipe")
    if not isinstance(recipe, str) or recipe not in RECIPE_NAMES:
        raise ValueError(f"wave.recipe must be one of {sorted(RECIPE_NAMES)}")

    dock_budget = _require_int(
        wave.get("dock_budget", 48), "wave.dock_budget", min_value=1, max_value=256
    )
    max_depth = _require_int(
        wave.get("max_depth", 2), "wave.max_depth", min_value=1, max_value=4
    )
    workers = _require_int(
        wave.get("workers", 4), "wave.workers", min_value=1, max_value=16
    )
    chemprop_pool = _require_int(
        wave.get("chemprop_pool", max(dock_budget * 4, 64)),
        "wave.chemprop_pool",
        min_value=dock_budget,
        max_value=2000,
    )
    min_shared = _require_int(
        wave.get("min_shared_contacts", 3),
        "wave.min_shared_contacts",
        min_value=0,
        max_value=20,
    )
    default_promote = (
        DEFAULT_QED_PEN_PROMOTE if recipe in QED_PEN_RECIPES else DEFAULT_PROMOTE_THRESHOLD
    )
    promote = _require_number(
        wave.get("promote_threshold", default_promote),
        "wave.promote_threshold",
    )
    if promote > -10.0 or promote < -20.0:
        raise ValueError("wave.promote_threshold must be in [-20, -10]")

    seed = wave.get("seed", DEFAULT_DOCK_SEED)
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("wave.seed must be an integer")
    target = wave.get("target", DEFAULT_TARGET)
    if not isinstance(target, str) or not target.strip():
        raise ValueError("wave.target must be a non-empty string")
    dry_run = wave.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise ValueError("wave.dry_run must be a boolean")
    force = wave.get("force", False)
    if not isinstance(force, bool):
        raise ValueError("wave.force must be a boolean")
    use_chemprop = wave.get("use_chemprop", True)
    if not isinstance(use_chemprop, bool):
        raise ValueError("wave.use_chemprop must be a boolean")
    write_pose_reports = wave.get("write_pose_reports", False)
    if not isinstance(write_pose_reports, bool):
        raise ValueError("wave.write_pose_reports must be a boolean")
    parents_file = wave.get("parents_file")
    if parents_file is not None and not isinstance(parents_file, str):
        raise ValueError("wave.parents_file must be a string path when set")
    if parents_file is not None and parents_file.strip():
        if not Path(parents_file).is_file():
            raise ValueError(f"wave.parents_file not found: {parents_file}")
        parents_file = parents_file.strip()
    else:
        parents_file = None

    score_metric_raw = wave.get("score_metric")
    if score_metric_raw is None:
        score_metric = "f2_qed_pen" if recipe in QED_PEN_RECIPES else "docking"
    elif not isinstance(score_metric_raw, str):
        raise ValueError("wave.score_metric must be a string when set")
    else:
        key = score_metric_raw.strip().lower()
        if key in {"docking", "dock", "f2"}:
            score_metric = "docking"
        elif key in {"f2_qed_pen", "qed_pen", "objective"}:
            score_metric = "f2_qed_pen"
        else:
            raise ValueError("wave.score_metric must be 'docking' or 'f2_qed_pen'")
    if recipe in QED_PEN_RECIPES and score_metric != "f2_qed_pen":
        raise ValueError(f"{recipe} requires score_metric='f2_qed_pen'")
    if recipe not in QED_PEN_RECIPES and score_metric != "docking":
        raise ValueError(f"recipe {recipe!r} requires score_metric='docking'")

    parents_raw = wave.get("parents")
    parents: list[dict[str, Any]] | None = None
    if parents_raw is not None:
        if not isinstance(parents_raw, Sequence) or isinstance(parents_raw, (str, bytes)):
            raise ValueError("wave.parents must be a list of SMILES or {smiles} maps")
        parents = _normalize_parent_rows(parents_raw, source="wave.parents")
        if not parents:
            raise ValueError("wave.parents must contain at least one valid SMILES")
        if len(parents) > 12:
            raise ValueError("wave.parents may contain at most 12 molecules")
    if recipe in QED_PEN_RECIPES and parents is None and parents_file is None:
        raise ValueError(
            f"{recipe} requires wave.parents (meta-selected SMILES) "
            "or parents_file"
        )
    if recipe in QED_PEN_ESCAPE_RECIPES and parents:
        # Soft gate: prefer parents tagged escape/distant; still allow SMILES-only.
        for row in parents:
            tag = str(row.get("tag") or row.get("role") or "").lower()
            if tag in {"leader", "local", "exploit"}:
                raise ValueError(
                    "qed_pen_scaffold_escape parents must not be tagged "
                    f"leader/local/exploit (got tag={tag!r})"
                )

    return {
        "recipe": recipe,
        "dock_budget": dock_budget,
        "max_depth": max_depth,
        "workers": workers,
        "chemprop_pool": chemprop_pool,
        "min_shared_contacts": min_shared,
        "promote_threshold": promote,
        "seed": seed,
        "target": target.strip(),
        "dry_run": dry_run,
        "force": force,
        "use_chemprop": use_chemprop,
        "write_pose_reports": write_pose_reports,
        "score_metric": score_metric,
        "parents_file": parents_file,
        "parents": parents,
    }


def _normalize_parent_rows(
    rows: Sequence[Any],
    *,
    source: str = "wave.parents",
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        smiles = ""
        payload: dict[str, Any] = {}
        if isinstance(row, str):
            smiles = row.strip()
        elif isinstance(row, Mapping):
            payload = dict(row)
            smiles = str(payload.get("smiles") or "").strip()
        if not smiles:
            continue
        can = _canon(smiles) or smiles
        if can in seen:
            continue
        seen.add(can)
        score = payload.get("score", payload.get("objective_score", payload.get("docking_score")))
        out.append({
            "smiles": can,
            "score": float(score) if score is not None else None,
            "tag": payload.get("tag") or payload.get("role") or source,
            "allow_oversize_parent": bool(payload.get("allow_oversize_parent")),
            "source": source,
        })
    return out


def _canon(smiles: str) -> str | None:
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    try:
        return Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
    except Exception:
        return None


def _props(smiles: str) -> dict[str, Any] | None:
    from rdkit import Chem
    from rdkit.Chem import Descriptors, Lipinski

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    unassigned = sum(
        label == "?"
        for _, label in Chem.FindMolChiralCenters(mol, includeUnassigned=True)
    )
    return {
        "mw": round(float(Descriptors.MolWt(mol)), 2),
        "ha": int(mol.GetNumHeavyAtoms()),
        "rot": int(Lipinski.NumRotatableBonds(mol)),
        "charge": int(Chem.GetFormalCharge(mol)),
        "unassigned_stereo": int(unassigned),
    }


def _limits_for_recipe(recipe: str | RecipeSpec) -> tuple[float, int, int]:
    name = recipe.name if isinstance(recipe, RecipeSpec) else str(recipe)
    if name in QED_PEN_RECIPES:
        return QED_PEN_MAX_MW, QED_PEN_MAX_HA, QED_PEN_MAX_ROT
    return MAX_MW, MAX_HA, MAX_ROT


def in_limit(
    smiles: str,
    *,
    max_mw: float = MAX_MW,
    max_ha: int = MAX_HA,
    max_rot: int = MAX_ROT,
) -> bool:
    props = _props(smiles)
    if props is None:
        return False
    return (
        props["mw"] <= max_mw
        and props["ha"] <= max_ha
        and props["rot"] <= max_rot
        and props["charge"] == 0
        and props["unassigned_stereo"] == 0
    )


def _qed_of_smiles(smiles: str) -> float | None:
    try:
        from rdkit import Chem
        from rdkit.Chem import QED
    except Exception:
        return None
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    try:
        return float(QED.qed(mol))
    except Exception:
        return None


def f2_qed_pen_score(dock_score: float, smiles: str) -> float | None:
    """Objective f = F2 + 10*(1-QED)."""
    qed = _qed_of_smiles(smiles)
    if qed is None:
        return None
    return float(dock_score) + 10.0 * (1.0 - float(qed))


def _is_closed_ha37_like(smiles: str) -> bool:
    """Heuristic: fused closed azepine/diene scaffold at HA≥37."""
    props = _props(smiles)
    if props is None or props["ha"] < 37:
        return False
    # Open-ring vinyl chain marker absent + fused CC1=C pattern present.
    if "C=CC=C(F)CCC" in smiles or "C=CC=C(F)CCCC" in smiles:
        return False
    return "C3=C(" in smiles or "C1=C3" in smiles or "CC1=C" in smiles


def _count_fluorines(smiles: str) -> int:
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return 0
    return sum(1 for a in mol.GetAtoms() if a.GetAtomicNum() == 9)


def _count_terminal_methyls(smiles: str) -> int:
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return 0
    return sum(
        1
        for a in mol.GetAtoms()
        if a.GetAtomicNum() == 6 and a.GetDegree() == 1 and a.GetTotalNumHs() >= 3
    )


def keeps_me_and_fluorines(parent: str, child: str) -> bool:
    """True when child keeps parent Me count and F count (HA37 dual-edit guard)."""
    return (
        _count_fluorines(child) >= _count_fluorines(parent)
        and _count_terminal_methyls(child) >= _count_terminal_methyls(parent)
    )


def _nobridge_ch2_deletes(smiles: str) -> list[tuple[str, str]]:
    """Delete ring CH2 bridges and reconnect neighbors (HA37→HA36 nobridge).

    Coded operator matching the campaign prompt's "nobridge (delete CH2)" —
    not a free-form LLM edit.
    """
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return []
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    candidates = [
        a.GetIdx()
        for a in mol.GetAtoms()
        if (
            a.GetAtomicNum() == 6
            and a.GetDegree() == 2
            and a.GetTotalNumHs() == 2
            and a.IsInRing()
            and not a.GetIsAromatic()
        )
    ]
    for idx in candidates:
        atom = mol.GetAtomWithIdx(idx)
        nbrs = atom.GetNeighbors()
        if len(nbrs) != 2:
            continue
        i1, i2 = nbrs[0].GetIdx(), nbrs[1].GetIdx()
        rw = Chem.RWMol(mol)
        if rw.GetBondBetweenAtoms(i1, i2) is None:
            try:
                rw.AddBond(i1, i2, Chem.BondType.SINGLE)
            except Exception:
                continue
        # RemoveAtom shifts indices > idx; i1/i2 already bonded so safe.
        try:
            rw.RemoveAtom(idx)
            new = rw.GetMol()
            Chem.SanitizeMol(new)
            cs = Chem.MolToSmiles(new, canonical=True, isomericSmiles=True)
        except Exception:
            continue
        if not cs or cs in seen:
            continue
        seen.add(cs)
        out.append((cs, "nobridge_ch2"))
    return out


def _diene_ch_deletes(smiles: str) -> list[tuple[str, str]]:
    """Contract fused diene by deleting aliphatic ring =CH- (not Me / not F)."""
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return []
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for atom in mol.GetAtoms():
        if atom.GetAtomicNum() != 6:
            continue
        if atom.GetIsAromatic() or not atom.IsInRing():
            continue
        if atom.GetDegree() != 2 or atom.GetTotalNumHs() != 1:
            continue
        # Prefer carbons on non-aromatic double bonds.
        bonds = atom.GetBonds()
        if not any(b.GetBondType() == Chem.BondType.DOUBLE for b in bonds):
            continue
        nbrs = atom.GetNeighbors()
        if len(nbrs) != 2:
            continue
        i1, i2 = nbrs[0].GetIdx(), nbrs[1].GetIdx()
        idx = atom.GetIdx()
        rw = Chem.RWMol(mol)
        if rw.GetBondBetweenAtoms(i1, i2) is None:
            try:
                rw.AddBond(i1, i2, Chem.BondType.SINGLE)
            except Exception:
                continue
        try:
            rw.RemoveAtom(idx)
            new = rw.GetMol()
            Chem.SanitizeMol(new)
            cs = Chem.MolToSmiles(new, canonical=True, isomericSmiles=True)
        except Exception:
            continue
        if not cs or cs in seen:
            continue
        seen.add(cs)
        out.append((cs, "diene_contract"))
    return out


def _atom_swaps(smiles: str, *, modes: set[str]) -> list[tuple[str, str]]:
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return []
    out: list[tuple[str, str]] = []

    def _commit(rw: Any, tag: str) -> None:
        try:
            new = rw.GetMol()
            Chem.SanitizeMol(new)
            cs = Chem.MolToSmiles(new, canonical=True, isomericSmiles=True)
            if cs:
                out.append((cs, tag))
        except Exception:
            return

    if "halogen_swap" in modes:
        for smarts, atomic, tag in (("[F]", 17, "F_to_Cl"), ("[Cl]", 9, "Cl_to_F")):
            patt = Chem.MolFromSmarts(smarts)
            if patt is None:
                continue
            for match in mol.GetSubstructMatches(patt):
                rw = Chem.RWMol(mol)
                rw.GetAtomWithIdx(match[0]).SetAtomicNum(atomic)
                _commit(rw, tag)

    if "aza" in modes:
        # Aromatic carbon → nitrogen (net HA0).
        for atom in mol.GetAtoms():
            if atom.GetAtomicNum() != 6 or not atom.GetIsAromatic():
                continue
            if atom.GetTotalNumHs() < 1 and atom.GetDegree() >= 3:
                # quaternary-ish aromatic C often fails; still try.
                pass
            rw = Chem.RWMol(mol)
            rw.GetAtomWithIdx(atom.GetIdx()).SetAtomicNum(7)
            _commit(rw, "aza_C_to_N")

    if "f_migrate" in modes or "contract_swap" in modes:
        # Move F: remove one F and add F on another aromatic CH.
        f_idxs = [
            a.GetIdx() for a in mol.GetAtoms() if a.GetAtomicNum() == 9 and a.GetDegree() == 1
        ]
        ch_idxs = [
            a.GetIdx()
            for a in mol.GetAtoms()
            if a.GetAtomicNum() == 6 and a.GetIsAromatic() and a.GetTotalNumHs() >= 1
        ]
        for fi in f_idxs[:4]:
            neighbors = mol.GetAtomWithIdx(fi).GetNeighbors()
            if not neighbors:
                continue
            neighbor = neighbors[0].GetIdx()
            for ci in ch_idxs[:8]:
                if ci == neighbor:
                    continue
                rw = Chem.RWMol(mol)
                rw.RemoveAtom(fi)
                new_ci = ci if ci < fi else ci - 1
                try:
                    rw.AddAtom(Chem.Atom(9))
                    f_new = rw.GetNumAtoms() - 1
                    rw.AddBond(new_ci, f_new, Chem.BondType.SINGLE)
                    _commit(rw, "f_migrate")
                except Exception:
                    continue

    if "contract_swap" in modes:
        # O→NH on aromatic/heterocycle oxygen (then shrinks can delete elsewhere).
        for atom in mol.GetAtoms():
            if atom.GetAtomicNum() != 8 or atom.GetDegree() != 2:
                continue
            rw = Chem.RWMol(mol)
            rw.GetAtomWithIdx(atom.GetIdx()).SetAtomicNum(7)
            _commit(rw, "O_to_NH")

    return out


def _expand_one_parent(
    parent: Mapping[str, Any],
    *,
    recipe: RecipeSpec,
    max_depth: int,
    seen: set[str],
) -> list[dict[str, Any]]:
    from strategy_planner.enum_edits import (
        enumerate_grows_for_parent,
        enumerate_shrinks_for_parent,
    )

    psmi = _canon(str(parent["smiles"]))
    if not psmi:
        return []
    pscore = parent.get("score")
    parent_props = _props(psmi)
    if parent_props is None:
        return []
    parent_ha = int(parent_props["ha"])
    max_mw, max_ha, max_rot = _limits_for_recipe(recipe)
    allow_oversize = bool(parent.get("allow_oversize_parent")) or recipe.allow_oversize_parents
    if parent_ha > max_ha and not allow_oversize:
        return []

    kids: list[dict[str, Any]] = []

    def _take(smi: str, edit: str, kind: str, depth: int = 1) -> None:
        can = _canon(smi)
        if not can or can in seen:
            return
        # Never dock a no-op / parent echo.
        if can == psmi:
            return
        if not in_limit(can, max_mw=max_mw, max_ha=max_ha, max_rot=max_rot):
            return
        child_props = _props(can)
        if child_props is None:
            return
        if recipe.require_net_ha0 and child_props["ha"] != parent_ha:
            return
        if recipe.ban_ring_close_ha37 and _is_closed_ha37_like(can):
            return
        # Contract path: must reduce HA from oversize parents.
        if allow_oversize and parent_ha > max_ha and child_props["ha"] >= parent_ha:
            return
        if allow_oversize and parent_ha > max_ha and child_props["ha"] > max_ha:
            return
        if recipe.ban_grow_me and edit.startswith("grow_me"):
            return
        if recipe.keep_me_and_fluorines and not keeps_me_and_fluorines(psmi, can):
            return
        seen.add(can)
        kids.append({
            "smiles": can,
            "parent": psmi,
            "parent_score": pscore,
            "parent_tag": parent.get("tag"),
            "edit": edit,
            "kind": kind,
            "depth": depth,
            "recipe": recipe.name,
            **child_props,
        })

    modes = set(recipe.modes)
    if "nobridge" in modes:
        for cs, tag in _nobridge_ch2_deletes(psmi):
            _take(cs, tag, "nobridge", 1)
        for cs, tag in _diene_ch_deletes(psmi):
            _take(cs, tag, "nobridge", 1)

    if "shrink" in modes:
        for child in enumerate_shrinks_for_parent(
            psmi, max_depth=max_depth, max_mw=max_mw, max_ha=max_ha, max_rot=max_rot
        ):
            _take(child.smiles, child.edit, "shrink", child.depth)

    if "grow_f" in modes or "grow_me" in modes:
        for child in enumerate_grows_for_parent(
            psmi,
            include_f=("grow_f" in modes),
            max_mw=max_mw,
            max_ha=max_ha,
            max_rot=max_rot,
        ):
            if child.edit == "grow_f" and "grow_f" in modes:
                _take(child.smiles, child.edit, "grow_f", child.depth)
            elif child.edit == "grow_me" and "grow_me" in modes:
                _take(child.smiles, child.edit, "grow_me", child.depth)

    for cs, tag in _atom_swaps(psmi, modes=modes):
        _take(cs, tag, "swap", 1)

    if "brics" in modes:
        try:
            from strategy_planner.brics_replace import brics_replace

            donors = [p["smiles"] for p in _HA37_PARENTS]
            picks = brics_replace(
                parent_smiles=[psmi],
                fragment_donors=donors + [psmi],
                n_children=24,
                mw_band=(200.0, MAX_MW),
            )
            for child in picks.children:
                _take(child.smiles, "brics_replace", "brics", 1)
        except Exception:
            pass

    return kids


def load_parents_file(path: Path | str) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rows: list[dict[str, Any]] = []
    if isinstance(data, dict) and "smiles" in data:
        rows = [data]
    elif isinstance(data, dict) and "roles" in data:
        for role in (data.get("roles") or {}).values():
            rows.extend(role or [])
    elif isinstance(data, dict) and "members" in data:
        rows = list(data.get("members") or [])
    elif isinstance(data, dict) and "molecules" in data:
        rows = list(data.get("molecules") or [])
    elif isinstance(data, list):
        rows = data
    else:
        raise ValueError(f"Unrecognized parents format: {path}")
    out: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, str):
            out.append({"smiles": row})
        elif isinstance(row, dict) and row.get("smiles"):
            score = row.get("score", row.get("docking_score"))
            obj = row.get("objective_score")
            qed = row.get("qed")
            try:
                score_f = float(score) if score is not None else None
            except (TypeError, ValueError):
                score_f = None
            try:
                obj_f = float(obj) if obj is not None else None
            except (TypeError, ValueError):
                obj_f = None
            try:
                qed_f = float(qed) if qed is not None else None
            except (TypeError, ValueError):
                qed_f = None
            out.append({
                "smiles": row["smiles"],
                "score": score_f,
                "objective_score": obj_f,
                "qed": qed_f,
                "tag": row.get("tag") or row.get("role"),
                "score_source": row.get("score_source"),
                "allow_oversize_parent": bool(row.get("allow_oversize_parent")),
            })
    return out


def parents_for_recipe(
    recipe: str,
    *,
    parents_file: str | Path | None = None,
    parents: Sequence[Any] | None = None,
) -> list[dict[str, Any]]:
    if parents is not None:
        rows = _normalize_parent_rows(parents, source="wave.parents")
        if not rows:
            raise ValueError("wave.parents must contain at least one valid SMILES")
        return rows
    if parents_file:
        return load_parents_file(parents_file)
    if recipe == "all_gaps":
        merged: list[dict[str, Any]] = []
        seen: set[str] = set()
        for name in ("ha37_contract", "cl_pyridazine_net_ha0", "open_ring_tighten"):
            for parent in RECIPES[name].parents:
                can = _canon(parent["smiles"])
                if not can or can in seen:
                    continue
                seen.add(can)
                merged.append({**parent, "smiles": can, "source_recipe": name})
        return merged
    baked = [dict(p) for p in RECIPES[recipe].parents]
    if not baked and recipe in QED_PEN_RECIPES:
        raise ValueError(
            f"recipe {recipe!r} has no baked-in parents; "
            "pass wave.parents (preferred) or parents_file"
        )
    return baked


def expand_wave_candidates(
    recipe: str,
    *,
    max_depth: int = 2,
    parents_file: str | Path | None = None,
    parents: Sequence[Any] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Deterministic candidate expansion (no docking). Used by runner + tests."""
    if recipe not in RECIPE_NAMES:
        raise ValueError(f"Unknown recipe: {recipe}")
    recipe_names = (
        ["ha37_contract", "cl_pyridazine_net_ha0", "open_ring_tighten"]
        if recipe == "all_gaps"
        else [recipe]
    )
    seen: set[str] = set()
    kids: list[dict[str, Any]] = []
    shared_parents: list[dict[str, Any]] | None = None
    if parents is not None or (parents_file and recipe in QED_PEN_RECIPES):
        shared_parents = parents_for_recipe(
            recipe, parents_file=parents_file, parents=parents
        )
    for name in recipe_names:
        spec = RECIPES[name]
        if shared_parents is not None:
            parent_rows = shared_parents
        elif parents_file and recipe != "all_gaps":
            parent_rows = load_parents_file(parents_file)
        elif parents_file and recipe == "all_gaps":
            parent_rows = load_parents_file(parents_file)
        else:
            parent_rows = list(spec.parents)
        for parent in parent_rows:
            kids.extend(
                _expand_one_parent(
                    parent, recipe=spec, max_depth=max_depth, seen=seen
                )
            )
            if limit is not None and len(kids) >= limit:
                return kids[:limit]
    return kids


def load_wave_parent_candidates(
    seeds_path: Path | str | None,
    *,
    max_n: int = 12,
) -> list[dict[str, Any]]:
    """Top seed elites for meta to pick as ``wave.parents`` (qed_pen_local_sar)."""
    if seeds_path is None:
        return []
    path = Path(seeds_path)
    if not path.is_file():
        return []
    rows = load_parents_file(path)
    scored: list[dict[str, Any]] = []
    for row in rows:
        smi = str(row.get("smiles") or "").strip()
        if not smi:
            continue
        can = _canon(smi) or smi
        # Prefer objective_score when present (f2_qed_pen seed files store raw + f).
        score = row.get("objective_score")
        if score is None:
            score = row.get("score")
        try:
            score_f = float(score) if score is not None else None
        except (TypeError, ValueError):
            score_f = None
        dock = row.get("score") if row.get("objective_score") is not None else row.get("dock_score")
        try:
            dock_f = float(dock) if dock is not None else None
        except (TypeError, ValueError):
            dock_f = None
        scored.append({
            "smiles": can,
            "score": score_f,
            "tag": row.get("tag") or row.get("role") or "seed",
            "qed": row.get("qed"),
            "dock_score": dock_f,
            "source": "seeds",
            "score_source": row.get("score_source"),
        })
    scored.sort(key=lambda r: (r["score"] is None, r["score"] if r["score"] is not None else 0.0))
    return scored[: max(0, int(max_n))]


def load_wave_parents_from_run(
    run_dir: Path | str | None,
    *,
    max_n: int = 12,
) -> list[dict[str, Any]]:
    """Best in-run docked molecules (from round rankings / elites) as wave parents."""
    if run_dir is None:
        return []
    root = Path(run_dir)
    if not root.is_dir():
        return []
    by_smiles: dict[str, dict[str, Any]] = {}

    def _consider(
        *,
        smiles: str,
        score: float,
        tag: str,
        qed: float | None = None,
        dock_score: float | None = None,
    ) -> None:
        can = _canon(smiles) or smiles
        if not can:
            return
        prev = by_smiles.get(can)
        if prev is None or float(score) < float(prev["score"]):
            by_smiles[can] = {
                "smiles": can,
                "score": float(score),
                "tag": tag,
                "qed": qed,
                "dock_score": dock_score,
                "source": "run",
            }

    for elites_path in sorted(root.glob("round_*/elites.json")):
        try:
            payload = json.loads(elites_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for member in payload.get("members") or []:
            if not isinstance(member, dict):
                continue
            smi = member.get("smiles")
            score = member.get("score")
            if not isinstance(smi, str) or score is None:
                continue
            try:
                score_f = float(score)
            except (TypeError, ValueError):
                continue
            _consider(
                smiles=smi,
                score=score_f,
                tag=str(member.get("mode") or "elite"),
            )

    for analysis_path in sorted(root.glob("round_*/docking_analysis.json")):
        try:
            analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for entry in analysis.get("ranking") or []:
            if not isinstance(entry, dict):
                continue
            smi = entry.get("smiles")
            score = entry.get("score")
            if not isinstance(smi, str) or score is None:
                continue
            try:
                score_f = float(score)
            except (TypeError, ValueError):
                continue
            raw = entry.get("raw_docking_score")
            try:
                raw_f = float(raw) if raw is not None else None
            except (TypeError, ValueError):
                raw_f = None
            qed = entry.get("qed")
            try:
                qed_f = float(qed) if qed is not None else None
            except (TypeError, ValueError):
                qed_f = None
            _consider(
                smiles=smi,
                score=score_f,
                tag=str(entry.get("mode") or "ranking"),
                qed=qed_f,
                dock_score=raw_f,
            )

    ranked = sorted(
        by_smiles.values(),
        key=lambda r: (r["score"], r["smiles"]),
    )
    return ranked[: max(0, int(max_n))]


def merge_wave_parent_pools(
    *pools: Sequence[Mapping[str, Any]],
    max_n: int = 12,
) -> list[dict[str, Any]]:
    """Dedup by SMILES (best score wins), then take top ``max_n``."""
    by_smiles: dict[str, dict[str, Any]] = {}
    for pool in pools:
        for row in pool or []:
            if not isinstance(row, Mapping):
                continue
            smi = str(row.get("smiles") or "").strip()
            if not smi:
                continue
            can = _canon(smi) or smi
            score = row.get("score")
            try:
                score_f = float(score) if score is not None else None
            except (TypeError, ValueError):
                score_f = None
            prev = by_smiles.get(can)
            if prev is None:
                by_smiles[can] = {
                    "smiles": can,
                    "score": score_f,
                    "tag": row.get("tag"),
                    "qed": row.get("qed"),
                    "dock_score": row.get("dock_score"),
                    "source": row.get("source"),
                }
                continue
            if score_f is None:
                continue
            if prev.get("score") is None or float(score_f) < float(prev["score"]):
                by_smiles[can] = {
                    "smiles": can,
                    "score": score_f,
                    "tag": row.get("tag"),
                    "qed": row.get("qed"),
                    "dock_score": row.get("dock_score"),
                    "source": row.get("source"),
                }
    ranked = sorted(
        by_smiles.values(),
        key=lambda r: (r["score"] is None, r["score"] if r["score"] is not None else 0.0, r["smiles"]),
    )
    return ranked[: max(0, int(max_n))]


def parent_smiles_for_recipe(
    recipe: str,
    *,
    parents_file: str | Path | None = None,
    parents: Sequence[Any] | None = None,
) -> set[str]:
    """Canonical parent SMILES for a recipe (banned from the dock queue)."""
    out: set[str] = set()
    for parent in parents_for_recipe(
        recipe, parents_file=parents_file, parents=parents
    ):
        can = _canon(str(parent.get("smiles") or ""))
        if can:
            out.add(can)
    return out


def collect_already_docked(wave_roots: Sequence[Path | str] | None) -> set[str]:
    """Gather SMILES that were actually docked (not mere expansion lists).

    Only ``results.jsonl`` and ``docking/mol_*/meta.json`` count. Dry-run
    ``candidates.json`` / ``dock_queue.json`` must not poison the ban set —
    otherwise a wave under ``scripts/outputs/`` bans everything after scanning
    sibling experiment folders.
    """
    found: set[str] = set()
    if not wave_roots:
        return found
    for root in wave_roots:
        root_path = Path(root)
        if not root_path.is_dir():
            continue
        results_path = root_path / "results.jsonl"
        if results_path.is_file():
            try:
                text = results_path.read_text(encoding="utf-8")
            except OSError:
                text = ""
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict) or not row.get("smiles"):
                    continue
                # Only count rows that actually have a dock score / status.
                if row.get("score") is None and row.get("status") not in {
                    "ok", "cached", "failed",
                }:
                    continue
                can = _canon(str(row["smiles"]))
                if can:
                    found.add(can)
        docking = root_path / "docking"
        if docking.is_dir():
            for meta_path in docking.glob("mol_*/meta.json"):
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(meta, dict) and meta.get("smiles"):
                    can = _canon(str(meta["smiles"]))
                    if can:
                        found.add(can)
    return found


def filter_dock_queue(
    rows: Sequence[Mapping[str, Any]],
    *,
    ban: set[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Drop parents, no-ops, and already-docked SMILES from the dock queue."""
    banned = set(ban or ())
    kept: list[dict[str, Any]] = []
    stats = {"input": len(rows), "banned": 0, "parent_echo": 0, "dup_in_queue": 0}
    seen: set[str] = set()
    for row in rows:
        can = _canon(str(row.get("smiles") or ""))
        if not can:
            stats["banned"] += 1
            continue
        parent = _canon(str(row.get("parent") or "")) if row.get("parent") else None
        if parent and can == parent:
            stats["parent_echo"] += 1
            continue
        if can in banned:
            stats["banned"] += 1
            continue
        if can in seen:
            stats["dup_in_queue"] += 1
            continue
        seen.add(can)
        kept.append(dict(row))
    stats["kept"] = len(kept)
    return kept, stats


def dock_queue_content_hash(queue: Sequence[Mapping[str, Any]]) -> str:
    """Stable hash of the dock queue SMILES set (order-independent)."""
    smiles = sorted(
        {
            can
            for row in queue
            if (can := _canon(str(row.get("smiles") or ""))) is not None
        }
    )
    payload = "\n".join(smiles).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def load_wave_hash_history(path: Path | str | None) -> set[str]:
    if path is None:
        return set()
    hist = Path(path)
    if not hist.is_file():
        return set()
    seen: set[str] = set()
    for line in hist.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        digest = row.get("queue_hash") if isinstance(row, dict) else None
        if isinstance(digest, str) and digest:
            seen.add(digest)
    return seen


def append_wave_hash(
    path: Path | str | None,
    *,
    queue_hash: str,
    recipe: str,
    n_queue: int,
    status: str,
) -> None:
    if path is None:
        return
    hist = Path(path)
    hist.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "queue_hash": queue_hash,
        "recipe": recipe,
        "n_queue": n_queue,
        "status": status,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with hist.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def _chemprop_rank(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not rows:
        return rows
    print(f"[wave] chemprop ranking {len(rows)} candidates …", flush=True)
    t0 = time.monotonic()
    try:
        import logging

        # ChemProp/Lightning dump CLI INFO + tqdm into the terminal; keep our [wave] lines.
        for name in ("chemprop", "chemprop.cli", "chemprop.cli.main", "chemprop.cli.predict", "lightning"):
            logging.getLogger(name).setLevel(logging.WARNING)

        from workflow_controller.team_scoring import ChempropPredictor

        root = Path(__file__).resolve().parents[2]
        ckpt = root / "models" / "chemprop_f2_full_cluster.ckpt"
        meta = root / "models" / "chemprop_f2_metadata.json"
        if not ckpt.is_file():
            print("[wave] chemprop skipped (checkpoint missing)", flush=True)
            return rows
        pred = ChempropPredictor(
            model_path=str(ckpt),
            metadata_path=str(meta) if meta.is_file() else None,
            prediction_column="F2",
        )
        scores = pred.predict_many([r["smiles"] for r in rows])
        for row, measurement in zip(rows, scores):
            val = getattr(measurement, "score", measurement)
            row["chemprop"] = float(val) if val is not None else 0.0
        rows.sort(key=lambda r: r.get("chemprop", 0.0))
        print(
            f"[wave] chemprop done in {time.monotonic() - t0:.1f}s "
            f"(best_pred={rows[0].get('chemprop')})",
            flush=True,
        )
    except Exception as exc:
        print(f"[wave] chemprop failed ({type(exc).__name__}: {exc})", flush=True)
        for row in rows:
            row.setdefault("chemprop_error", f"{type(exc).__name__}: {exc}")
    return rows


def _contact_set(report: Mapping[str, Any] | None) -> set[tuple[str, str]]:
    if not report or report.get("status") != "ok":
        return set()
    out: set[tuple[str, str]] = set()
    for itype, residues in (report.get("interactions") or {}).items():
        for res in residues or []:
            out.add((str(itype), str(res)))
    return out


def shared_contact_count(
    parent_report: Mapping[str, Any] | None,
    child_report: Mapping[str, Any] | None,
) -> int:
    return len(_contact_set(parent_report) & _contact_set(child_report))


def _dock_one(job: tuple[Any, ...]) -> dict[str, Any]:
    index, row, work_root, target, seed, ph, timeout, write_pose = job
    work = Path(work_root) / f"mol_{index:04d}"
    work.mkdir(parents=True, exist_ok=True)
    (work / "meta.json").write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
    cached = work / "result.json"
    if cached.is_file():
        try:
            score = json.loads(cached.read_text(encoding="utf-8"))["measurement"]["score"]
            pose = None
            pose_path = work / "pose_report.json"
            if pose_path.is_file():
                pose = json.loads(pose_path.read_text(encoding="utf-8"))
            return {
                **row,
                "index": index,
                "score": float(score),
                "status": "cached",
                "vina_seed": seed,
                "work_dir": str(work),
                "pose_report": pose,
            }
        except Exception:
            pass
    from workflow_controller.docking import DockstringDocker

    docker = DockstringDocker(
        target=target, seed=seed, pH=ph, num_cpus=1, timeout_seconds=timeout
    )
    t0 = time.monotonic()
    try:
        res = docker.dock(row["smiles"], work)
        score = float(res["measurement"]["score"])
        pose = None
        if write_pose:
            try:
                from docking_selection.pose_report import write_pose_report

                pose = write_pose_report(work, score=score, smiles=row["smiles"])
            except Exception:
                pose = None
        return {
            **row,
            "index": index,
            "score": score,
            "status": "ok",
            "vina_seed": seed,
            "elapsed": time.monotonic() - t0,
            "work_dir": str(work),
            "pose_report": pose,
        }
    except Exception as exc:
        (work / "error.txt").write_text(
            f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}", encoding="utf-8"
        )
        return {
            **row,
            "index": index,
            "score": None,
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "vina_seed": seed,
            "work_dir": str(work),
        }


def dock_candidates(
    queue: Sequence[Mapping[str, Any]],
    *,
    work_root: Path,
    workers: int,
    seed: int,
    target: str = DEFAULT_TARGET,
    timeout: int = 300,
    write_pose_reports: bool = False,
    promote_threshold: float = DEFAULT_PROMOTE_THRESHOLD,
) -> list[dict[str, Any]]:
    work_root.mkdir(parents=True, exist_ok=True)
    total = len(queue)
    jobs = [
        (i, dict(row), str(work_root), target, seed, 7.4, timeout, write_pose_reports)
        for i, row in enumerate(queue)
    ]
    print(
        f"[wave] docking {total} molecules · workers={workers} · seed={seed}"
        f"{' · pose_reports=on' if write_pose_reports else ''}",
        flush=True,
    )
    results: list[dict[str, Any]] = []
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_dock_one, job): job[0] for job in jobs}
        done = 0
        for fut in as_completed(futs):
            rec = fut.result()
            results.append(rec)
            done += 1
            remaining = total - done
            scores = [r["score"] for r in results if r.get("score") is not None]
            best = min(scores) if scores else None
            n_hit = sum(1 for s in scores if s <= promote_threshold)
            n_fail = sum(1 for r in results if r.get("status") == "failed")
            score_s = f"{best:.3f}" if best is not None else "—"
            last = rec.get("score")
            last_s = f"{float(last):.3f}" if last is not None else "fail"
            print(
                f"[wave] dock {done}/{total} remaining={remaining} "
                f"best={score_s} ≤{promote_threshold}={n_hit} failed={n_fail} "
                f"last={last_s} t={time.monotonic() - t0:.0f}s",
                flush=True,
            )
    results.sort(
        key=lambda r: (
            r.get("score") is None,
            r.get("score") if r.get("score") is not None else 0.0,
        )
    )
    return results


def apply_pose_guidance(
    results: Sequence[Mapping[str, Any]],
    *,
    parent_poses: Mapping[str, Mapping[str, Any]] | None = None,
    min_shared_contacts: int = 3,
) -> list[dict[str, Any]]:
    """Annotate docked rows with shared parent contacts; demote contact-loss."""
    parent_poses = parent_poses or {}
    out: list[dict[str, Any]] = []
    for row in results:
        item = dict(row)
        parent = item.get("parent")
        parent_pose = parent_poses.get(str(parent)) if parent else None
        child_pose = item.get("pose_report")
        if isinstance(child_pose, Mapping):
            shared = shared_contact_count(parent_pose, child_pose)
            item["shared_contacts"] = shared
            item["pose_keep"] = (
                True if parent_pose is None or min_shared_contacts <= 0
                else shared >= min_shared_contacts
            )
        else:
            item["shared_contacts"] = None
            # No child pose → do not drop (pose is soft guidance).
            item["pose_keep"] = True
        out.append(item)
    # Prefer pose_keep, then better (more negative) score.
    out.sort(
        key=lambda r: (
            not bool(r.get("pose_keep", True)),
            r.get("score") is None,
            float(r["score"]) if r.get("score") is not None else 0.0,
        )
    )
    return out


def promoted_seed_payload(
    results: Sequence[Mapping[str, Any]],
    *,
    promote_threshold: float,
    recipe: str,
    seed: int = DEFAULT_DOCK_SEED,
    score_metric: str = "docking",
) -> dict[str, Any]:
    elites: list[dict[str, Any]] = []
    seen: set[str] = set()
    max_mw, max_ha, max_rot = _limits_for_recipe(recipe)
    for row in results:
        score = row.get("score")
        smi = row.get("smiles")
        if score is None or not isinstance(smi, str):
            continue
        if float(score) > promote_threshold:
            continue
        if not in_limit(smi, max_mw=max_mw, max_ha=max_ha, max_rot=max_rot):
            continue
        can = _canon(smi)
        if not can or can in seen:
            continue
        parent = _canon(str(row.get("parent") or "")) if row.get("parent") else None
        if parent and can == parent:
            continue
        seen.add(can)
        props = _props(can) or {}
        elite: dict[str, Any] = {
            "smiles": can,
            "score": float(score),
            "score_source": f"offline_wave:{recipe}",
            "role": "elite",
            "tag": row.get("parent_tag") or row.get("edit"),
            "mw": props.get("mw"),
            "ha": props.get("ha"),
            "rot": props.get("rot"),
        }
        if score_metric == "f2_qed_pen":
            elite["objective_score"] = float(score)
            elite["score_is_objective"] = True
            elite["score_metric"] = "f2_qed_pen"
            if row.get("qed") is not None:
                elite["qed"] = float(row["qed"])
            dock = row.get("docking_score", row.get("dock_score"))
            if dock is not None:
                elite["dock_score"] = float(dock)
        elites.append(elite)
    elites.sort(key=lambda r: r["score"])
    out: dict[str, Any] = {
        "schema_version": 1,
        "target": DEFAULT_TARGET,
        "docking_seed": seed,
        "roles": {"elite": elites, "diverse": [], "explore": []},
        "wave_recipe": recipe,
        "promote_threshold": promote_threshold,
        "n_promoted": len(elites),
        "score_metric": score_metric,
    }
    if score_metric == "f2_qed_pen":
        out["objective"] = "minimize F2 + 10*(1-QED)"
        out["optimization_metric"] = {
            "kind": "f2_qed_pen",
            "weight": 10.0,
            "direction": "minimize",
            "endpoint": "F2_qed_pen",
            "units": "kcal/mol_eq",
        }
    return out


def annotate_f2_qed_pen_scores(
    results: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Replace docking ``score`` with f = F2 + 10*(1-QED); keep raw dock separately."""
    out: list[dict[str, Any]] = []
    for row in results:
        item = dict(row)
        dock = item.get("score")
        smi = item.get("smiles")
        if dock is None or not isinstance(smi, str):
            out.append(item)
            continue
        qed = _qed_of_smiles(smi)
        item["docking_score"] = float(dock)
        item["dock_score"] = float(dock)
        if qed is None:
            item["qed"] = None
            item["score"] = None
            item["objective_score"] = None
        else:
            f = float(dock) + 10.0 * (1.0 - float(qed))
            item["qed"] = float(qed)
            item["score"] = f
            item["objective_score"] = f
            item["score_metric"] = "f2_qed_pen"
        out.append(item)
    return out


def merge_promoted_into_seeds(
    seeds_path: Path,
    promoted: Mapping[str, Any],
    *,
    backup: bool = True,
) -> dict[str, Any]:
    """Prepend promoted elites into an existing seeds JSON (dedupe by SMILES)."""
    seeds_path = Path(seeds_path)
    if seeds_path.is_file():
        current = json.loads(seeds_path.read_text(encoding="utf-8"))
    else:
        current = {
            "schema_version": 1,
            "target": DEFAULT_TARGET,
            "docking_seed": DEFAULT_DOCK_SEED,
            "roles": {"elite": [], "diverse": [], "explore": []},
        }
    if backup and seeds_path.is_file():
        bak = seeds_path.with_suffix(seeds_path.suffix + ".pre_wave.bak")
        bak.write_text(seeds_path.read_text(encoding="utf-8"), encoding="utf-8")

    roles = current.setdefault("roles", {})
    if not isinstance(roles, dict):
        roles = {}
        current["roles"] = roles
    elite = list(roles.get("elite") or [])
    incoming = list((promoted.get("roles") or {}).get("elite") or [])
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    added = 0
    for row in incoming + elite:
        if not isinstance(row, dict) or not row.get("smiles"):
            continue
        can = _canon(row["smiles"])
        if not can or can in seen:
            continue
        seen.add(can)
        merged.append({**row, "smiles": can})
        if row in incoming:
            added += 1
    roles["elite"] = merged
    seeds_path.parent.mkdir(parents=True, exist_ok=True)
    seeds_path.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    return {
        "seeds_path": str(seeds_path),
        "n_elite": len(merged),
        "n_promoted_added": added,
    }


def run_offline_wave(
    wave: Mapping[str, Any],
    *,
    out_dir: Path | str,
    seeds_path: Path | str | None = None,
    parent_pose_dirs: Mapping[str, Path | str] | None = None,
    dock_fn: Callable[..., list[dict[str, Any]]] | None = None,
    history_path: Path | str | None = None,
    prior_wave_dirs: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Expand → filter → ChemProp → dock → pose-filter → promote.

    ``wave`` is validated via ``validate_wave_spec``. When ``dry_run`` is true,
    docking is skipped and the artifact records expansion only.

    Dedup: SHA256 of the filtered dock-queue SMILES is checked against
    ``history_path`` (default: ``<out_dir.parent>/wave_queue_hashes.jsonl``).
    Identical queues short-circuit as ``skipped_duplicate`` unless ``force``.
    """
    spec = validate_wave_spec(wave)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    hist_path = Path(history_path) if history_path else (out.parent / WAVE_HASH_FILENAME)

    recipe = spec["recipe"]
    score_metric = str(spec.get("score_metric") or "docking")
    print(
        f"[wave] expand recipe={recipe} max_depth={spec['max_depth']} "
        f"score_metric={score_metric} …",
        flush=True,
    )
    candidates = expand_wave_candidates(
        recipe,
        max_depth=spec["max_depth"],
        parents_file=spec.get("parents_file"),
        parents=spec.get("parents"),
    )
    ban = parent_smiles_for_recipe(
        recipe,
        parents_file=spec.get("parents_file"),
        parents=spec.get("parents"),
    )
    # Never auto-scan out_dir.parent — scripts/outputs/ has hundreds of unrelated
    # experiment folders. Callers must pass prior_wave_dirs explicitly (meta does).
    if prior_wave_dirs:
        ban |= collect_already_docked(prior_wave_dirs)

    filtered_candidates, filter_stats = filter_dock_queue(candidates, ban=ban)
    print(
        f"[wave] expanded={len(candidates)} after_ban={len(filtered_candidates)} "
        f"banned={filter_stats.get('banned', 0)} parent_echo={filter_stats.get('parent_echo', 0)}",
        flush=True,
    )
    if spec["use_chemprop"]:
        ranked = _chemprop_rank(list(filtered_candidates))
    else:
        print("[wave] chemprop skipped (use_chemprop=false)", flush=True)
        ranked = list(filtered_candidates)
    pool = ranked[: int(spec["chemprop_pool"])]
    dock_queue = pool[: int(spec["dock_budget"])]
    queue_hash = dock_queue_content_hash(dock_queue)
    print(
        f"[wave] dock_queue={len(dock_queue)}/{len(filtered_candidates)} "
        f"hash={queue_hash[:12]}",
        flush=True,
    )

    artifact: dict[str, Any] = {
        "schema_version": 1,
        "wave": spec,
        "n_candidates": len(candidates),
        "n_candidates_after_ban": len(filtered_candidates),
        "filter_stats": filter_stats,
        "n_dock_queue": len(dock_queue),
        "queue_hash": queue_hash,
        "out_dir": str(out),
    }
    (out / "candidates.json").write_text(
        json.dumps(candidates[:500], indent=2) + "\n", encoding="utf-8"
    )
    (out / "dock_queue.json").write_text(
        json.dumps(dock_queue, indent=2) + "\n", encoding="utf-8"
    )

    prior_hashes = load_wave_hash_history(hist_path)
    if (
        not spec["force"]
        and not spec["dry_run"]
        and queue_hash in prior_hashes
        and dock_queue
    ):
        artifact.update({
            "status": "skipped_duplicate",
            "results": [],
            "n_docked": 0,
            "n_promoted": 0,
            "n_success_le155": 0,
            "best_dock": None,
            "edit_counts": _count_edits(candidates),
            "history_path": str(hist_path),
        })
        (out / "wave_result.json").write_text(
            json.dumps(artifact, indent=2, default=str) + "\n", encoding="utf-8"
        )
        return artifact

    if spec["dry_run"]:
        artifact.update({
            "status": "dry_run",
            "results": [],
            "promoted": promoted_seed_payload(
                [],
                promote_threshold=spec["promote_threshold"],
                recipe=recipe,
                seed=spec["seed"],
                score_metric=score_metric,
            ),
            "edit_counts": _count_edits(candidates),
            "history_path": str(hist_path),
        })
        (out / "wave_result.json").write_text(
            json.dumps(artifact, indent=2, default=str) + "\n", encoding="utf-8"
        )
        return artifact

    if not dock_queue:
        artifact.update({
            "status": "empty_queue",
            "results": [],
            "n_docked": 0,
            "n_promoted": 0,
            "n_success_le155": 0,
            "best_dock": None,
            "edit_counts": _count_edits(candidates),
            "history_path": str(hist_path),
        })
        (out / "wave_result.json").write_text(
            json.dumps(artifact, indent=2, default=str) + "\n", encoding="utf-8"
        )
        return artifact

    parent_poses: dict[str, Any] = {}
    if parent_pose_dirs:
        from docking_selection.pose_report import load_pose_report

        for smi, path in parent_pose_dirs.items():
            report = load_pose_report(path)
            if report:
                can = _canon(smi)
                if can:
                    parent_poses[can] = report

    if dock_fn is not None:
        results = dock_fn(
            dock_queue,
            work_root=out / "docking",
            workers=spec["workers"],
            seed=spec["seed"],
            target=spec["target"],
        )
    else:
        # For QED-pen, promote uses f-units; dock still uses raw Vina for pose keep.
        dock_promote = (
            -20.0 if score_metric == "f2_qed_pen" else float(spec["promote_threshold"])
        )
        results = dock_candidates(
            dock_queue,
            work_root=out / "docking",
            workers=spec["workers"],
            seed=spec["seed"],
            target=spec["target"],
            write_pose_reports=bool(spec["write_pose_reports"] or parent_poses),
            promote_threshold=dock_promote,
        )
    if score_metric == "f2_qed_pen":
        results = annotate_f2_qed_pen_scores(results)
    if spec["write_pose_reports"] or parent_poses:
        guided = apply_pose_guidance(
            results,
            parent_poses=parent_poses,
            min_shared_contacts=spec["min_shared_contacts"],
        )
    else:
        guided = [{**dict(r), "pose_keep": True, "shared_contacts": None} for r in results]
        guided.sort(
            key=lambda r: (
                r.get("score") is None,
                float(r["score"]) if r.get("score") is not None else 0.0,
            )
        )
    # Soft preference: if any pose_keep survivors with scores, prefer them for promote.
    keepers = [r for r in guided if r.get("pose_keep", True) and r.get("score") is not None]
    promote_src = keepers or [r for r in guided if r.get("score") is not None]
    promoted = promoted_seed_payload(
        promote_src,
        promote_threshold=spec["promote_threshold"],
        recipe=recipe,
        seed=spec["seed"],
        score_metric=score_metric,
    )
    (out / "results.jsonl").write_text(
        "".join(json.dumps(r, default=str) + "\n" for r in guided), encoding="utf-8"
    )
    (out / "promoted_seeds.json").write_text(
        json.dumps(promoted, indent=2) + "\n", encoding="utf-8"
    )

    merge_info = None
    if seeds_path is not None and promoted.get("n_promoted", 0) > 0:
        merge_info = merge_promoted_into_seeds(Path(seeds_path), promoted)

    scores = [float(r["score"]) for r in guided if r.get("score") is not None]
    raw_docks = [
        float(r["docking_score"])
        for r in guided
        if r.get("docking_score") is not None
    ]
    if not raw_docks:
        raw_docks = scores
    artifact.update({
        "status": "completed",
        "score_metric": score_metric,
        "n_docked": len(scores),
        "best_dock": min(scores) if scores else None,
        "best_raw_dock": min(raw_docks) if raw_docks else None,
        "n_success_le155": sum(1 for s in raw_docks if s <= -15.5),
        "n_success_soft": sum(
            1 for s in scores if s <= float(spec["promote_threshold"])
        ),
        "n_promoted": promoted.get("n_promoted", 0),
        "promoted": promoted,
        "seeds_merge": merge_info,
        "edit_counts": _count_edits(candidates),
        "pose_keep_rate": (
            sum(1 for r in guided if r.get("pose_keep")) / len(guided) if guided else None
        ),
        "history_path": str(hist_path),
    })
    append_wave_hash(
        hist_path,
        queue_hash=queue_hash,
        recipe=recipe,
        n_queue=len(dock_queue),
        status="completed",
    )
    (out / "wave_result.json").write_text(
        json.dumps(artifact, indent=2, default=str) + "\n", encoding="utf-8"
    )
    return artifact


def _count_edits(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        key = str(row.get("kind") or row.get("edit") or "unknown")
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))
