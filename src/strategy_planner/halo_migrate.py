"""Net-HA0 F/Cl migration: strip halogen at one site, place on another aromatic CH."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

TOOL_NAME = "halo_migrate"


class HaloChild(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str
    parent: str
    edit: str
    source: str = TOOL_NAME


class HaloPicks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = TOOL_NAME
    arguments: dict = Field(default_factory=dict)
    children: list[HaloChild] = Field(default_factory=list)
    status: Literal["ok", "empty", "failed"] = "ok"
    error_type: str | None = None


def _canon(mol) -> str | None:
    from rdkit import Chem

    try:
        return Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
    except Exception:
        return None


def _in_limit(mol, *, max_mw: float, max_ha: int, max_rot: int) -> bool:
    from rdkit import Chem
    from rdkit.Chem import Descriptors, Lipinski

    try:
        if int(Chem.GetFormalCharge(mol)) != 0:
            return False
        if float(Descriptors.MolWt(mol)) > max_mw:
            return False
        if int(Lipinski.HeavyAtomCount(mol)) > max_ha:
            return False
        if int(Lipinski.NumRotatableBonds(mol)) > max_rot:
            return False
    except Exception:
        return False
    return True


def _strip_halogen(mol, atomic_num: int) -> list[tuple[Any, int]]:
    """Return (mol_without_X, parent_atom_idx_that_lost_X) for each terminal X."""
    from rdkit import Chem

    out: list[tuple[Any, int]] = []
    for atom in mol.GetAtoms():
        if atom.GetAtomicNum() != atomic_num or atom.GetDegree() != 1:
            continue
        parent_idx = atom.GetNeighbors()[0].GetIdx()
        x_idx = atom.GetIdx()
        rw = Chem.RWMol(mol)
        rw.RemoveAtom(x_idx)
        try:
            Chem.SanitizeMol(rw)
            # parent index shifts if x_idx < parent_idx
            new_parent = parent_idx if parent_idx < x_idx else parent_idx - 1
            out.append((Chem.Mol(rw), new_parent))
        except Exception:
            continue
    return out


def _add_halogen_sites(mol, atomic_num: int, *, skip_atom: int | None = None) -> list:
    from rdkit import Chem

    out = []
    for atom in mol.GetAtoms():
        if not atom.GetIsAromatic():
            continue
        if atom.GetAtomicNum() != 6:
            continue
        if atom.GetTotalNumHs() < 1:
            continue
        if skip_atom is not None and atom.GetIdx() == skip_atom:
            continue
        rw = Chem.RWMol(mol)
        new_idx = rw.AddAtom(Chem.Atom(atomic_num))
        rw.AddBond(atom.GetIdx(), new_idx, Chem.BondType.SINGLE)
        try:
            Chem.SanitizeMol(rw)
            out.append(Chem.Mol(rw))
        except Exception:
            continue
    return out


def halo_migrate(
    *,
    parent_smiles: list[str],
    n_children: int = 16,
    max_mw: float = 500.0,
    max_ha: int = 36,
    max_rot: int = 8,
    migrate_f: bool = True,
    migrate_cl: bool = True,
    exclude_smiles: list[str] | set[str] | None = None,
) -> HaloPicks:
    """Move F/Cl from one attachment to another aromatic CH (net HA0)."""
    arguments: dict[str, Any] = {
        "n_children": int(n_children),
        "n_parents": len(parent_smiles or []),
        "migrate_f": bool(migrate_f),
        "migrate_cl": bool(migrate_cl),
    }
    empty = HaloPicks(tool=TOOL_NAME, arguments=arguments, children=[], status="empty")
    if n_children < 1 or not parent_smiles:
        return empty
    try:
        from rdkit import Chem
    except Exception as exc:
        return HaloPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type=type(exc).__name__,
        )

    exclude = set(exclude_smiles or [])
    children: list[HaloChild] = []
    seen: set[str] = set(exclude)
    species: list[tuple[int, str]] = []
    if migrate_f:
        species.append((9, "f_migrate"))
    if migrate_cl:
        species.append((17, "cl_migrate"))

    for raw in parent_smiles:
        if len(children) >= n_children:
            break
        mol = Chem.MolFromSmiles(raw)
        if mol is None:
            continue
        parent = _canon(mol)
        if not parent:
            continue
        for atomic_num, edit_name in species:
            if len(children) >= n_children:
                break
            for stripped, origin_idx in _strip_halogen(mol, atomic_num):
                if len(children) >= n_children:
                    break
                for prod in _add_halogen_sites(
                    stripped, atomic_num, skip_atom=origin_idx
                ):
                    if len(children) >= n_children:
                        break
                    smi = _canon(prod)
                    if not smi or smi == parent or smi in seen or "." in smi:
                        continue
                    if not _in_limit(
                        prod, max_mw=max_mw, max_ha=max_ha, max_rot=max_rot
                    ):
                        continue
                    seen.add(smi)
                    children.append(
                        HaloChild(
                            smiles=smi,
                            parent=parent,
                            edit=edit_name,
                            source=TOOL_NAME,
                        )
                    )

    status: Literal["ok", "empty"] = "ok" if children else "empty"
    return HaloPicks(
        tool=TOOL_NAME, arguments=arguments, children=children, status=status
    )
