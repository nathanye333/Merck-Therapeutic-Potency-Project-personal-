"""Reaction-constrained explore: apply a small set of reaction SMARTS to parents."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

TOOL_NAME = "rxn_explore"

# Reaction SMARTS (reactant>>product). Includes aromatic C–H edits so
# oxadiazolone-style elites (few classical FG) still yield children.
_RXNS: list[tuple[str, str]] = [
    ("me_to_f", "[c:1][CH3]>>[c:1]F"),
    ("me_to_cl", "[c:1][CH3]>>[c:1]Cl"),
    ("me_to_oh", "[c:1][CH3]>>[c:1]O"),
    ("aryl_me", "[cH:1]>>[c:1]C"),
    ("aryl_f", "[cH:1]>>[c:1]F"),
    ("aryl_cl", "[cH:1]>>[c:1]Cl"),
    ("aryl_ome", "[cH:1]>>[c:1]OC"),
    ("amide_n_methyl", "[C:1](=[O:2])[NH2:3]>>[C:1](=[O:2])[NH:3]C"),
    ("phenol_omethyl", "[c:1][OH:2]>>[c:1][O:2]C"),
    ("aniline_acetyl", "[c:1][NH2:2]>>[c:1][NH:2]C(=O)C"),
    ("carboxyl_methyl_ester", "[C:1](=[O:2])[OH:3]>>[C:1](=[O:2])[O:3]C"),
]


class RxnChild(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str
    parent: str
    reaction: str
    source: str = TOOL_NAME


class RxnPicks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = TOOL_NAME
    arguments: dict = Field(default_factory=dict)
    children: list[RxnChild] = Field(default_factory=list)
    status: Literal["ok", "empty", "failed"] = "ok"
    error_type: str | None = None


def rxn_explore(
    *,
    parent_smiles: list[str],
    n_children: int = 10,
    max_mw: float = 500.0,
    max_ha: int = 36,
    exclude_smiles: list[str] | set[str] | None = None,
) -> RxnPicks:
    arguments: dict[str, Any] = {
        "n_children": int(n_children),
        "n_parents": len(parent_smiles or []),
        "n_reactions": len(_RXNS),
    }
    empty = RxnPicks(tool=TOOL_NAME, arguments=arguments, children=[], status="empty")
    if n_children < 1 or not parent_smiles:
        return empty
    try:
        from rdkit import Chem
        from rdkit.Chem import AllChem, Descriptors, Lipinski
    except Exception as exc:
        return RxnPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type=type(exc).__name__,
        )

    exclude = set(exclude_smiles or [])
    children: list[RxnChild] = []
    seen: set[str] = set(exclude)
    rxn_objs: list[tuple[str, Any]] = []
    for name, smarts in _RXNS:
        try:
            rxn = AllChem.ReactionFromSmarts(smarts)
        except Exception:
            continue
        if rxn is not None:
            rxn_objs.append((name, rxn))

    for raw in parent_smiles:
        if len(children) >= n_children:
            break
        mol = Chem.MolFromSmiles(raw)
        if mol is None:
            continue
        try:
            parent = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
        except Exception:
            continue
        for name, rxn in rxn_objs:
            if len(children) >= n_children:
                break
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
                        smi = Chem.MolToSmiles(prod, canonical=True, isomericSmiles=True)
                    except Exception:
                        continue
                    if not smi or smi == parent or smi in seen or "." in smi:
                        continue
                    try:
                        if float(Descriptors.MolWt(prod)) > max_mw:
                            continue
                        if int(Lipinski.HeavyAtomCount(prod)) > max_ha:
                            continue
                    except Exception:
                        continue
                    seen.add(smi)
                    children.append(
                        RxnChild(
                            smiles=smi, parent=parent, reaction=name, source=TOOL_NAME
                        )
                    )

    status: Literal["ok", "empty"] = "ok" if children else "empty"
    return RxnPicks(
        tool=TOOL_NAME, arguments=arguments, children=children, status=status
    )
