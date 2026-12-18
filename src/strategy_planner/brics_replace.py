"""BRICS single-fragment replace: swap one BRICS fragment on a parent."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

TOOL_NAME = "brics_replace"


class BricsReplaceChild(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str
    parent: str
    source: str = TOOL_NAME


class BricsReplacePicks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = TOOL_NAME
    arguments: dict = Field(default_factory=dict)
    children: list[BricsReplaceChild] = Field(default_factory=list)
    status: Literal["ok", "empty", "failed"] = "ok"
    error_type: str | None = None


def _canon(smiles: str) -> str | None:
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    try:
        return Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
    except Exception:
        return None


def brics_replace(
    *,
    parent_smiles: list[str],
    fragment_donors: list[str] | None = None,
    n_children: int = 12,
    mw_band: tuple[float, float] | None = None,
) -> BricsReplacePicks:
    """Replace one BRICS fragment using donors from other parents."""
    arguments: dict[str, Any] = {
        "n_children": int(n_children),
        "n_parents": len(parent_smiles or []),
        "n_donors": len(fragment_donors or parent_smiles or []),
    }
    empty = BricsReplacePicks(
        tool=TOOL_NAME, arguments=arguments, children=[], status="empty"
    )
    if n_children < 1 or not parent_smiles:
        return empty
    try:
        from rdkit import Chem
        from rdkit.Chem import BRICS, Descriptors
    except Exception as exc:
        return BricsReplacePicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type=type(exc).__name__,
        )

    donors = list(fragment_donors or parent_smiles)
    donor_frags: list = []
    seen_frag: set[str] = set()
    for raw in donors:
        mol = Chem.MolFromSmiles(raw)
        if mol is None:
            continue
        try:
            for frag in BRICS.BRICSDecompose(mol):
                if frag in seen_frag:
                    continue
                seen_frag.add(frag)
                fm = Chem.MolFromSmiles(frag)
                if fm is not None:
                    donor_frags.append(fm)
        except Exception:
            continue
    if len(donor_frags) < 2:
        return empty

    children: list[BricsReplaceChild] = []
    seen: set[str] = set()
    for raw in parent_smiles:
        if len(children) >= n_children:
            break
        parent = _canon(raw)
        if not parent:
            continue
        mol = Chem.MolFromSmiles(parent)
        if mol is None:
            continue
        try:
            parent_frags = list(BRICS.BRICSDecompose(mol))
        except Exception:
            continue
        if len(parent_frags) < 1:
            continue
        # Rebuild with parent frags + one extra donor frag (scramble off).
        frag_mols = []
        for frag in parent_frags:
            fm = Chem.MolFromSmiles(frag)
            if fm is not None:
                frag_mols.append(fm)
        for extra in donor_frags[:8]:
            if len(children) >= n_children:
                break
            try:
                builder = BRICS.BRICSBuild(frag_mols + [extra], scrambleReagents=False)
            except Exception:
                continue
            for built in builder:
                if len(children) >= n_children:
                    break
                try:
                    Chem.SanitizeMol(built)
                    smi = Chem.MolToSmiles(built, canonical=True, isomericSmiles=True)
                except Exception:
                    continue
                if not smi or "." in smi or smi == parent or smi in seen:
                    continue
                if mw_band is not None:
                    try:
                        mw = float(Descriptors.MolWt(built))
                    except Exception:
                        continue
                    if not (float(mw_band[0]) <= mw <= float(mw_band[1])):
                        continue
                seen.add(smi)
                children.append(
                    BricsReplaceChild(smiles=smi, parent=parent, source=TOOL_NAME)
                )
                break  # one child per extra frag attempt

    status: Literal["ok", "empty"] = "ok" if children else "empty"
    return BricsReplacePicks(
        tool=TOOL_NAME, arguments=arguments, children=children, status=status
    )
