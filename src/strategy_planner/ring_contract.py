"""Ring/bridge contraction: remove in-ring aliphatic CH2 and reconnect neighbors.

Also offers paired_swap: strip one terminal F then add F on a different aromatic CH
(net HA0) as a compact alternative to full halo_migrate when rings are saturated.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

TOOL_NAME = "ring_contract"


class RingChild(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str
    parent: str
    edit: str
    source: str = TOOL_NAME


class RingPicks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = TOOL_NAME
    arguments: dict = Field(default_factory=dict)
    children: list[RingChild] = Field(default_factory=list)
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


def _contract_ring_ch2(mol) -> list:
    """Delete degree-2 aliphatic in-ring CH2; bond its two neighbors together."""
    from rdkit import Chem

    out = []
    candidates = []
    for atom in mol.GetAtoms():
        if atom.GetAtomicNum() != 6:
            continue
        if atom.GetIsAromatic() or not atom.IsInRing():
            continue
        if atom.GetDegree() != 2:
            continue
        if atom.GetTotalNumHs() < 2:
            continue
        nbrs = atom.GetNeighbors()
        if len(nbrs) != 2:
            continue
        if any(n.GetAtomicNum() == 1 for n in nbrs):
            continue
        candidates.append(atom.GetIdx())

    for idx in candidates:
        atom = mol.GetAtomWithIdx(idx)
        nbr_idxs = [n.GetIdx() for n in atom.GetNeighbors()]
        if len(nbr_idxs) != 2:
            continue
        i, j = nbr_idxs
        rw = Chem.RWMol(mol)
        if rw.GetBondBetweenAtoms(i, j) is None:
            rw.AddBond(i, j, Chem.BondType.SINGLE)
        # RemoveAtom shifts indices; remove highest index first only if we remove
        # multiple — here one atom.
        rw.RemoveAtom(idx)
        try:
            Chem.SanitizeMol(rw)
            out.append(Chem.Mol(rw))
        except Exception:
            continue
    return out


def _paired_f_swap(mol) -> list:
    """Strip one F, add F on a different aromatic CH (net HA0)."""
    from rdkit import Chem

    out = []
    f_sites = []
    for atom in mol.GetAtoms():
        if atom.GetAtomicNum() != 9 or atom.GetDegree() != 1:
            continue
        parent = atom.GetNeighbors()[0]
        f_sites.append((atom.GetIdx(), parent.GetIdx()))

    for f_idx, parent_idx in f_sites:
        rw = Chem.RWMol(mol)
        rw.RemoveAtom(f_idx)
        try:
            Chem.SanitizeMol(rw)
            stripped = Chem.Mol(rw)
        except Exception:
            continue
        # parent index after removal
        origin = parent_idx if parent_idx < f_idx else parent_idx - 1
        for atom in stripped.GetAtoms():
            if not atom.GetIsAromatic() or atom.GetAtomicNum() != 6:
                continue
            if atom.GetTotalNumHs() < 1:
                continue
            if atom.GetIdx() == origin:
                continue
            rw2 = Chem.RWMol(stripped)
            new_f = rw2.AddAtom(Chem.Atom(9))
            rw2.AddBond(atom.GetIdx(), new_f, Chem.BondType.SINGLE)
            try:
                Chem.SanitizeMol(rw2)
                out.append(Chem.Mol(rw2))
            except Exception:
                continue
    return out


def ring_contract(
    *,
    parent_smiles: list[str],
    n_children: int = 16,
    max_mw: float = 500.0,
    max_ha: int = 36,
    max_rot: int = 8,
    paired_swap: bool = True,
    exclude_smiles: list[str] | set[str] | None = None,
) -> RingPicks:
    """Contract in-ring CH2 bridges; optionally emit paired F swaps."""
    arguments: dict[str, Any] = {
        "n_children": int(n_children),
        "n_parents": len(parent_smiles or []),
        "paired_swap": bool(paired_swap),
    }
    empty = RingPicks(tool=TOOL_NAME, arguments=arguments, children=[], status="empty")
    if n_children < 1 or not parent_smiles:
        return empty
    try:
        from rdkit import Chem
    except Exception as exc:
        return RingPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type=type(exc).__name__,
        )

    exclude = set(exclude_smiles or [])
    children: list[RingChild] = []
    seen: set[str] = set(exclude)

    for raw in parent_smiles:
        if len(children) >= n_children:
            break
        mol = Chem.MolFromSmiles(raw)
        if mol is None:
            continue
        parent = _canon(mol)
        if not parent:
            continue

        edits: list[tuple[str, Any]] = [
            ("ch2_contract", p) for p in _contract_ring_ch2(mol)
        ]
        if paired_swap:
            edits.extend(("paired_f_swap", p) for p in _paired_f_swap(mol))

        for edit_name, prod in edits:
            if len(children) >= n_children:
                break
            smi = _canon(prod)
            if not smi or smi == parent or smi in seen or "." in smi:
                continue
            if not _in_limit(prod, max_mw=max_mw, max_ha=max_ha, max_rot=max_rot):
                continue
            seen.add(smi)
            children.append(
                RingChild(smiles=smi, parent=parent, edit=edit_name, source=TOOL_NAME)
            )

    status: Literal["ok", "empty"] = "ok" if children else "empty"
    return RingPicks(
        tool=TOOL_NAME, arguments=arguments, children=children, status=status
    )
