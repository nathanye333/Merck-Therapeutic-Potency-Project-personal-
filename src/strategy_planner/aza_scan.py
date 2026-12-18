"""Net-HA0 aromatic CH→N aza insertions on elite parents."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

TOOL_NAME = "aza_scan"


class AzaChild(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str
    parent: str
    edit: str
    source: str = TOOL_NAME


class AzaPicks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = TOOL_NAME
    arguments: dict = Field(default_factory=dict)
    children: list[AzaChild] = Field(default_factory=list)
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


def aza_scan(
    *,
    parent_smiles: list[str],
    n_children: int = 16,
    max_mw: float = 500.0,
    max_ha: int = 36,
    max_rot: int = 8,
    exclude_smiles: list[str] | set[str] | None = None,
) -> AzaPicks:
    """Insert aromatic N at CH sites (one edit per child)."""
    arguments: dict[str, Any] = {
        "n_children": int(n_children),
        "n_parents": len(parent_smiles or []),
    }
    empty = AzaPicks(tool=TOOL_NAME, arguments=arguments, children=[], status="empty")
    if n_children < 1 or not parent_smiles:
        return empty
    try:
        from rdkit import Chem
        from rdkit.Chem import AllChem
    except Exception as exc:
        return AzaPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type=type(exc).__name__,
        )

    rxn = AllChem.ReactionFromSmarts("[cH:1]>>[n:1]")
    if rxn is None:
        return AzaPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type="NoValidReaction",
        )

    exclude = set(exclude_smiles or [])
    children: list[AzaChild] = []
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
        try:
            products = rxn.RunReactants((mol,))
        except Exception:
            continue
        for prod_tuple in products:
            if len(children) >= n_children:
                break
            for prod in prod_tuple:
                if len(children) >= n_children:
                    break
                try:
                    Chem.SanitizeMol(prod)
                    smi = _canon(prod)
                except Exception:
                    continue
                if not smi or smi == parent or smi in seen or "." in smi:
                    continue
                if not _in_limit(prod, max_mw=max_mw, max_ha=max_ha, max_rot=max_rot):
                    continue
                seen.add(smi)
                children.append(
                    AzaChild(smiles=smi, parent=parent, edit="ch_to_n", source=TOOL_NAME)
                )

    status: Literal["ok", "empty"] = "ok" if children else "empty"
    return AzaPicks(tool=TOOL_NAME, arguments=arguments, children=children, status=status)
