"""Simple graph mutations on elites (attachment / substituent edits)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

TOOL_NAME = "ga_mutate"

# Reaction SMARTS. Prefer Me→X swaps first so HA-capped elites still mutate;
# then aromatic C–H additions when there is HA/MW room.
_MUTATIONS: list[tuple[str, str]] = [
    ("me_to_f", "[c:1][CH3]>>[c:1]F"),
    ("me_to_cl", "[c:1][CH3]>>[c:1]Cl"),
    ("me_to_oh", "[c:1][CH3]>>[c:1]O"),
    ("me_to_ome", "[c:1][CH3]>>[c:1]OC"),
    ("me_to_h", "[c:1][CH3]>>[cH:1]"),
    ("add_me", "[cH:1]>>[c:1]C"),
    ("add_f", "[cH:1]>>[c:1]F"),
    ("add_cl", "[cH:1]>>[c:1]Cl"),
    ("add_oh", "[cH:1]>>[c:1]O"),
    ("add_ome", "[cH:1]>>[c:1]OC"),
]


class GaChild(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str
    parent: str
    mutation: str
    source: str = TOOL_NAME


class GaPicks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = TOOL_NAME
    arguments: dict = Field(default_factory=dict)
    children: list[GaChild] = Field(default_factory=list)
    status: Literal["ok", "empty", "failed"] = "ok"
    error_type: str | None = None


def ga_mutate(
    *,
    parent_smiles: list[str],
    n_children: int = 12,
    max_mw: float = 500.0,
    max_ha: int = 36,
    max_rot: int = 8,
    exclude_smiles: list[str] | set[str] | None = None,
) -> GaPicks:
    """Enumerate small graph mutations; ChemProp ranking happens downstream."""
    arguments: dict[str, Any] = {
        "n_children": int(n_children),
        "n_parents": len(parent_smiles or []),
        "n_mutations": len(_MUTATIONS),
    }
    empty = GaPicks(tool=TOOL_NAME, arguments=arguments, children=[], status="empty")
    if n_children < 1 or not parent_smiles:
        return empty
    try:
        from rdkit import Chem
        from rdkit.Chem import AllChem, Descriptors, Lipinski
    except Exception as exc:
        return GaPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type=type(exc).__name__,
        )

    rxns: list[tuple[str, Any]] = []
    for mut_name, smarts in _MUTATIONS:
        try:
            rxn = AllChem.ReactionFromSmarts(smarts)
        except Exception:
            continue
        if rxn is not None:
            rxns.append((mut_name, rxn))
    if not rxns:
        return GaPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type="NoValidReactions",
        )

    exclude = set(exclude_smiles or [])
    children: list[GaChild] = []
    seen: set[str] = set(exclude)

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
        for mut_name, rxn in rxns:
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
                        if int(Lipinski.NumRotatableBonds(prod)) > max_rot:
                            continue
                    except Exception:
                        continue
                    seen.add(smi)
                    children.append(
                        GaChild(
                            smiles=smi,
                            parent=parent,
                            mutation=mut_name,
                            source=TOOL_NAME,
                        )
                    )
                    break  # one site per mutation type per parent
                else:
                    continue
                break

    status: Literal["ok", "empty"] = "ok" if children else "empty"
    return GaPicks(
        tool=TOOL_NAME, arguments=arguments, children=children, status=status
    )
