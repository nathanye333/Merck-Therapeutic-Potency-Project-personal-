"""SELFIES random-walk mutations for scaffold escape (offline generator tool)."""

from __future__ import annotations

import random
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

TOOL_NAME = "selfies_mutate"

# Charged / radical-ish tokens that historically produced junk (e.g. carbocations).
_BLOCKED_TOKEN_SUBSTR = (
    "+1",
    "-1",
    "+2",
    "-2",
    "H0",
    "expl",
)


class SelfiesChild(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str
    parent: str
    mutation: str
    source: str = TOOL_NAME


class SelfiesPicks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = TOOL_NAME
    arguments: dict = Field(default_factory=dict)
    children: list[SelfiesChild] = Field(default_factory=list)
    status: Literal["ok", "empty", "failed"] = "ok"
    error_type: str | None = None


def _safe_alphabet() -> list[str]:
    import selfies as sf

    raw = list(sf.get_semantic_robust_alphabet())
    return [t for t in raw if not any(b in t for b in _BLOCKED_TOKEN_SUBSTR)]


def _passes_chem(
    mol: Any,
    *,
    max_mw: float,
    max_ha: int,
    max_rot: int,
    require_charge0: bool,
) -> bool:
    from rdkit import Chem
    from rdkit.Chem import Descriptors, Lipinski

    try:
        if require_charge0 and int(Chem.GetFormalCharge(mol)) != 0:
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


def _mutate_selfies(
    tokens: list[str],
    alphabet: list[str],
    rng: random.Random,
    *,
    n_edits: int,
) -> tuple[list[str], str]:
    """Apply 1..n_edits replace/insert/delete ops; return (new_tokens, op_tag)."""
    ops: list[str] = []
    out = list(tokens)
    for _ in range(max(1, n_edits)):
        if not out:
            tok = rng.choice(alphabet)
            out = [tok]
            ops.append("insert")
            continue
        kind = rng.choice(("replace", "replace", "insert", "delete"))
        i = rng.randrange(len(out))
        if kind == "replace":
            out[i] = rng.choice(alphabet)
            ops.append("replace")
        elif kind == "insert":
            out.insert(i, rng.choice(alphabet))
            ops.append("insert")
        else:
            if len(out) <= 2:
                out[i] = rng.choice(alphabet)
                ops.append("replace")
            else:
                del out[i]
                ops.append("delete")
    return out, "+".join(ops) if ops else "noop"


def selfies_mutate(
    *,
    parent_smiles: list[str],
    n_children: int = 12,
    max_mw: float = 500.0,
    max_ha: int = 36,
    max_rot: int = 8,
    max_attempts_per_child: int = 40,
    max_edits: int = 2,
    require_charge0: bool = True,
    exclude_smiles: list[str] | set[str] | None = None,
    seed: int | None = None,
) -> SelfiesPicks:
    """Random SELFIES walks off parents; strict chem filters before return."""
    arguments: dict[str, Any] = {
        "n_children": int(n_children),
        "n_parents": len(parent_smiles or []),
        "max_attempts_per_child": int(max_attempts_per_child),
        "max_edits": int(max_edits),
        "require_charge0": bool(require_charge0),
    }
    empty = SelfiesPicks(tool=TOOL_NAME, arguments=arguments, children=[], status="empty")
    if n_children < 1 or not parent_smiles:
        return empty

    try:
        import selfies as sf
        from rdkit import Chem
    except Exception as exc:
        return SelfiesPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type=type(exc).__name__,
        )

    try:
        alphabet = _safe_alphabet()
    except Exception as exc:
        return SelfiesPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type=type(exc).__name__,
        )
    if not alphabet:
        return SelfiesPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type="EmptyAlphabet",
        )

    rng = random.Random(seed)
    exclude = set(exclude_smiles or [])
    children: list[SelfiesChild] = []
    seen: set[str] = set(exclude)

    # Pre-encode parents once.
    encoded: list[tuple[str, list[str]]] = []
    for raw in parent_smiles:
        mol = Chem.MolFromSmiles(raw)
        if mol is None:
            continue
        try:
            parent = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
            enc = sf.encoder(parent)
        except Exception:
            continue
        if not enc:
            continue
        tokens = list(sf.split_selfies(enc))
        if tokens:
            encoded.append((parent, tokens))
    if not encoded:
        return empty

    attempts_budget = max(n_children * max_attempts_per_child, n_children)
    attempts = 0
    while len(children) < n_children and attempts < attempts_budget:
        attempts += 1
        parent, tokens = rng.choice(encoded)
        n_edits = 1 if max_edits <= 1 else rng.randint(1, max_edits)
        mut_tokens, op_tag = _mutate_selfies(tokens, alphabet, rng, n_edits=n_edits)
        try:
            mut_smi = sf.decoder("".join(mut_tokens))
        except Exception:
            continue
        if not mut_smi or "." in mut_smi:
            continue
        mol = Chem.MolFromSmiles(mut_smi)
        if mol is None:
            continue
        try:
            Chem.SanitizeMol(mol)
            smi = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
        except Exception:
            continue
        if not smi or smi == parent or smi in seen or "." in smi:
            continue
        # Reject radicals / odd valence leftovers
        try:
            if any(a.GetNumRadicalElectrons() > 0 for a in mol.GetAtoms()):
                continue
        except Exception:
            continue
        # Round-trip + Murcko: some SELFIES decode to Mols that still blow up
        # on scaffold extraction (pentavalent C etc.) and crash selection.
        try:
            mol2 = Chem.MolFromSmiles(smi)
            if mol2 is None:
                continue
            Chem.SanitizeMol(mol2)
            from rdkit.Chem.Scaffolds import MurckoScaffold

            MurckoScaffold.GetScaffoldForMol(mol2)
            mol = mol2
        except Exception:
            continue
        if not _passes_chem(
            mol,
            max_mw=max_mw,
            max_ha=max_ha,
            max_rot=max_rot,
            require_charge0=require_charge0,
        ):
            continue
        seen.add(smi)
        children.append(
            SelfiesChild(
                smiles=smi,
                parent=parent,
                mutation=op_tag,
                source=TOOL_NAME,
            )
        )

    status: Literal["ok", "empty"] = "ok" if children else "empty"
    arguments["n_attempts"] = attempts
    return SelfiesPicks(
        tool=TOOL_NAME, arguments=arguments, children=children, status=status
    )
