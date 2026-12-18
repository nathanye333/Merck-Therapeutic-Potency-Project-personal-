"""Matched-pair style deterministic transforms (halogen↔CF3, oxa↔thia, etc.)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

TOOL_NAME = "mmp_edits"

# (name, reactant_smarts, product_smarts) — RDKit ReplaceSubstructs
_TRANSFORMS: list[tuple[str, str, str]] = [
    ("cl_to_cf3", "[Cl]", "C(F)(F)F"),
    ("br_to_cf3", "[Br]", "C(F)(F)F"),
    ("f_to_cl", "[F]", "Cl"),
    ("cl_to_f", "[Cl]", "F"),
    ("ome_to_oh", "COc", "Oc"),
    ("oh_to_ome", "[OH]", "OC"),
    ("oxa_to_thia", "O1C=CC=C1", "S1C=CC=C1"),  # furan→thiophene (approx)
    ("s_to_o_ether", "[SX2]", "O"),
]


class MmpChild(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str
    parent: str
    edit: str
    source: str = TOOL_NAME


class MmpPicks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = TOOL_NAME
    arguments: dict = Field(default_factory=dict)
    children: list[MmpChild] = Field(default_factory=list)
    status: Literal["ok", "empty", "failed"] = "ok"
    error_type: str | None = None


def _canon_mol(mol) -> str | None:
    from rdkit import Chem

    try:
        return Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
    except Exception:
        return None


def mmp_edits(
    *,
    parent_smiles: list[str],
    n_children: int = 20,
    max_mw: float = 500.0,
    max_ha: int = 36,
    max_rot: int = 8,
    exclude_smiles: list[str] | set[str] | None = None,
) -> MmpPicks:
    arguments: dict[str, Any] = {
        "n_children": int(n_children),
        "n_parents": len(parent_smiles or []),
        "n_transforms": len(_TRANSFORMS),
    }
    empty = MmpPicks(tool=TOOL_NAME, arguments=arguments, children=[], status="empty")
    if n_children < 1 or not parent_smiles:
        return empty
    try:
        from rdkit import Chem
        from rdkit.Chem import Descriptors, Lipinski
    except Exception as exc:
        return MmpPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type=type(exc).__name__,
        )

    exclude = set(exclude_smiles or [])
    children: list[MmpChild] = []
    seen: set[str] = set(exclude)

    for raw in parent_smiles:
        if len(children) >= n_children:
            break
        mol = Chem.MolFromSmiles(raw)
        if mol is None:
            continue
        parent = _canon_mol(mol)
        if not parent:
            continue
        for edit_name, lhs, rhs in _TRANSFORMS:
            if len(children) >= n_children:
                break
            patt = Chem.MolFromSmarts(lhs)
            repl = Chem.MolFromSmiles(rhs)
            if patt is None or repl is None:
                continue
            try:
                products = Chem.ReplaceSubstructs(mol, patt, repl, replaceAll=False)
            except Exception:
                continue
            for prod in products:
                if len(children) >= n_children:
                    break
                try:
                    Chem.SanitizeMol(prod)
                    smi = _canon_mol(prod)
                except Exception:
                    continue
                if not smi or smi == parent or smi in seen or "." in smi:
                    continue
                try:
                    if float(Descriptors.MolWt(prod)) > max_mw:
                        continue
                    if int(Lipinski.HeavyAtomCount(prod)) > max_ha:
                        continue
                    if int(Lipinski.NumRotatableBonds(prod)) > max_rot:
                        continue
                except Exception:
                    continue
                seen.add(smi)
                children.append(
                    MmpChild(smiles=smi, parent=parent, edit=edit_name, source=TOOL_NAME)
                )

    status: Literal["ok", "empty"] = "ok" if children else "empty"
    return MmpPicks(
        tool=TOOL_NAME, arguments=arguments, children=children, status=status
    )
