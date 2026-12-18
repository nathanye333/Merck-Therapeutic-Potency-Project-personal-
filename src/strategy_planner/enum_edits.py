"""Deterministic enum-shrink / enum-grow planner tool (controller-injected).

Mirrors BRICS crossover: produce in-limit children from elites/niches by stripping
F/Me/OH/CF3 (shrink) or adding Me/F on aromatic CH (grow). Soft-fails to empty.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

TOOL_NAME = "enum_edits"
DEFAULT_MAX_DEPTH = 3
DEFAULT_NEAR_MW_SLACK = 25.0
DEFAULT_NEAR_HA_SLACK = 2


class EnumEditChild(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str
    parent: str
    edit: Literal["shrink", "grow_me", "grow_f"]
    depth: int = Field(ge=0)
    source: str = TOOL_NAME


class EnumEditPicks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = TOOL_NAME
    arguments: dict = Field(default_factory=dict)
    children: list[EnumEditChild] = Field(default_factory=list)
    status: Literal["ok", "empty", "failed"] = "ok"
    error_type: str | None = None


def _canon(mol) -> str | None:
    from rdkit import Chem

    try:
        return Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
    except Exception:
        return None


def _props(mol) -> tuple[float, int, int]:
    from rdkit.Chem import Descriptors, Lipinski

    return (
        float(Descriptors.MolWt(mol)),
        int(mol.GetNumHeavyAtoms()),
        int(Lipinski.NumRotatableBonds(mol)),
    )


def in_limit(
    mol,
    *,
    max_mw: float,
    max_ha: int,
    max_rot: int,
) -> bool:
    mw, ha, rot = _props(mol)
    return mw <= max_mw and ha <= max_ha and rot <= max_rot


def _strip_f_sites(mol) -> list:
    from rdkit import Chem

    out = []
    for atom in mol.GetAtoms():
        if atom.GetAtomicNum() != 9 or atom.GetDegree() != 1:
            continue
        rw = Chem.RWMol(mol)
        rw.RemoveAtom(atom.GetIdx())
        try:
            Chem.SanitizeMol(rw)
            out.append(Chem.Mol(rw))
        except Exception:
            continue
    return out


def _strip_me_sites(mol) -> list:
    from rdkit import Chem

    out = []
    for atom in mol.GetAtoms():
        if atom.GetAtomicNum() != 6:
            continue
        if atom.GetTotalNumHs() < 3 or atom.GetDegree() != 1:
            continue
        rw = Chem.RWMol(mol)
        rw.RemoveAtom(atom.GetIdx())
        try:
            Chem.SanitizeMol(rw)
            out.append(Chem.Mol(rw))
        except Exception:
            continue
    return out


def _strip_oh_sites(mol) -> list:
    from rdkit import Chem

    out = []
    for atom in mol.GetAtoms():
        if atom.GetAtomicNum() != 8:
            continue
        if atom.GetTotalNumHs() < 1 or atom.GetDegree() != 1:
            continue
        rw = Chem.RWMol(mol)
        rw.RemoveAtom(atom.GetIdx())
        try:
            Chem.SanitizeMol(rw)
            out.append(Chem.Mol(rw))
        except Exception:
            continue
    return out


def _cf3_to_x(mol, repl_smiles: str | None) -> list:
    from rdkit import Chem

    patt = Chem.MolFromSmarts("C(F)(F)F")
    if patt is None:
        return []
    out = []
    if repl_smiles is None:
        for match in mol.GetSubstructMatches(patt):
            rw = Chem.RWMol(mol)
            for idx in sorted(match, reverse=True):
                rw.RemoveAtom(idx)
            try:
                Chem.SanitizeMol(rw)
                out.append(Chem.Mol(rw))
            except Exception:
                continue
        return out
    repl = Chem.MolFromSmiles(repl_smiles)
    if repl is None:
        return []
    for replace_all in (False, True):
        for prod in Chem.ReplaceSubstructs(mol, patt, repl, replaceAll=replace_all):
            try:
                Chem.SanitizeMol(prod)
                out.append(prod)
            except Exception:
                continue
    return out


def _shrink_one_step(mol) -> list:
    kids = []
    kids.extend(_strip_f_sites(mol))
    kids.extend(_strip_me_sites(mol))
    kids.extend(_strip_oh_sites(mol))
    kids.extend(_cf3_to_x(mol, "C"))
    kids.extend(_cf3_to_x(mol, "F"))
    kids.extend(_cf3_to_x(mol, None))
    return kids


def _grow_me_sites(mol) -> list:
    from rdkit import Chem
    from rdkit.Chem import AllChem

    rxn = AllChem.ReactionFromSmarts("[cH:1]>>[c:1]C")
    out = []
    for prod in rxn.RunReactants((mol,)):
        child = prod[0]
        try:
            Chem.SanitizeMol(child)
            out.append(child)
        except Exception:
            continue
    return out


def _grow_f_sites(mol) -> list:
    from rdkit import Chem
    from rdkit.Chem import AllChem

    rxn = AllChem.ReactionFromSmarts("[cH:1]>>[c:1]F")
    out = []
    for prod in rxn.RunReactants((mol,)):
        child = prod[0]
        try:
            Chem.SanitizeMol(child)
            out.append(child)
        except Exception:
            continue
    return out


def parent_edit_modes(
    smiles: str,
    *,
    max_mw: float,
    max_ha: int,
    max_rot: int,
    near_mw_slack: float = DEFAULT_NEAR_MW_SLACK,
    near_ha_slack: int = DEFAULT_NEAR_HA_SLACK,
) -> set[Literal["shrink", "grow"]]:
    """Which enum modes to run for one parent.

    Over-limit → shrink. In-limit with Me room → grow. Near the wall (even
    in-limit) → also shrink so F/Me/OH/CF3 strips can free budget for grow.
    """
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return set()
    mw, ha, rot = _props(mol)
    modes: set[Literal["shrink", "grow"]] = set()
    over = mw > max_mw or ha > max_ha or rot > max_rot
    near = mw > max_mw - near_mw_slack or ha > max_ha - near_ha_slack
    if over or near:
        modes.add("shrink")
    room_mw = max_mw - mw
    room_ha = max_ha - ha
    if (not over) and room_mw >= 12.0 and room_ha >= 1 and rot <= max_rot:
        modes.add("grow")
    return modes


def enumerate_shrinks_for_parent(
    parent_smi: str,
    *,
    max_mw: float,
    max_ha: int,
    max_rot: int,
    max_depth: int = DEFAULT_MAX_DEPTH,
) -> list[EnumEditChild]:
    from rdkit import Chem

    parent = Chem.MolFromSmiles(parent_smi)
    if parent is None:
        return []
    parent_c = _canon(parent)
    if not parent_c:
        return []
    seen: set[str] = {parent_c}
    frontier = [parent]
    out: list[EnumEditChild] = []
    for depth in range(1, max(1, int(max_depth)) + 1):
        nxt = []
        for mol in frontier:
            for child in _shrink_one_step(mol):
                smi = _canon(child)
                if not smi or smi in seen:
                    continue
                seen.add(smi)
                nxt.append(child)
                if in_limit(child, max_mw=max_mw, max_ha=max_ha, max_rot=max_rot):
                    out.append(
                        EnumEditChild(
                            smiles=smi, parent=parent_c, edit="shrink", depth=depth
                        )
                    )
        frontier = nxt
        if not frontier:
            break
    return out


def enumerate_grows_for_parent(
    parent_smi: str,
    *,
    max_mw: float,
    max_ha: int,
    max_rot: int,
    include_f: bool = True,
) -> list[EnumEditChild]:
    from rdkit import Chem

    parent = Chem.MolFromSmiles(parent_smi)
    if parent is None:
        return []
    parent_c = _canon(parent)
    if not parent_c:
        return []
    if not in_limit(parent, max_mw=max_mw, max_ha=max_ha, max_rot=max_rot):
        return []
    out: list[EnumEditChild] = []
    seen: set[str] = {parent_c}
    for child in _grow_me_sites(parent):
        smi = _canon(child)
        if not smi or smi in seen:
            continue
        seen.add(smi)
        if in_limit(child, max_mw=max_mw, max_ha=max_ha, max_rot=max_rot):
            out.append(EnumEditChild(smiles=smi, parent=parent_c, edit="grow_me", depth=1))
    if include_f:
        for child in _grow_f_sites(parent):
            smi = _canon(child)
            if not smi or smi in seen:
                continue
            seen.add(smi)
            if in_limit(child, max_mw=max_mw, max_ha=max_ha, max_rot=max_rot):
                out.append(
                    EnumEditChild(smiles=smi, parent=parent_c, edit="grow_f", depth=1)
                )
    return out


def enum_edits(
    *,
    elite_smiles: list[str],
    niche_smiles: list[str] | None = None,
    elite_scores: dict[str, float] | None = None,
    n_children: int = 40,
    max_mw: float = 500.0,
    max_ha: int = 36,
    max_rot: int = 8,
    max_depth: int = DEFAULT_MAX_DEPTH,
    shrink_enabled: bool = True,
    grow_enabled: bool = True,
    near_mw_slack: float = DEFAULT_NEAR_MW_SLACK,
    near_ha_slack: int = DEFAULT_NEAR_HA_SLACK,
    prefer_parents: list[str] | None = None,
    focus_parents: list[str] | None = None,
    focus_distinct_edits: int = 1,
    exclude_smiles: list[str] | set[str] | None = None,
    champion_parents: list[str] | None = None,
    champion_grow_slots: int = 0,
) -> EnumEditPicks:
    """Produce deterministic enum-shrink/grow children. Soft-fails to empty.

    ``prefer_parents`` are enumerated first (unused roots / new docks).
    ``exclude_smiles`` skips already-known children so the quota fills with novelty.
    ``champion_parents`` + ``champion_grow_slots`` reserve grow picks from the
    run-best so multi-parent ranking cannot starve peak SAR.
    """
    arguments: dict[str, Any] = {
        "n_children": int(n_children),
        "max_depth": int(max_depth),
        "max_mw": float(max_mw),
        "max_ha": int(max_ha),
        "max_rot": int(max_rot),
        "shrink_enabled": bool(shrink_enabled),
        "grow_enabled": bool(grow_enabled),
        "n_elites": len(elite_smiles or []),
        "n_niche": len(niche_smiles or []),
        "n_prefer": len(prefer_parents or []),
        "focus_parents": list(focus_parents or []),
        "n_exclude": len(exclude_smiles or []),
        "n_champion_parents": len(champion_parents or []),
        "champion_parents": list(champion_parents or []),
        "champion_grow_slots": int(champion_grow_slots),
    }
    empty = EnumEditPicks(tool=TOOL_NAME, arguments=arguments, children=[], status="empty")
    if n_children < 1 or (not shrink_enabled and not grow_enabled):
        return empty
    try:
        from rdkit import Chem

        raw_scores = elite_scores or {}
        scores: dict[str, float] = {}
        parents: list[str] = []
        seen_p: set[str] = set()
        for raw in list(elite_smiles or []) + list(niche_smiles or []) + list(focus_parents or []):
            mol = Chem.MolFromSmiles(raw)
            if mol is None:
                continue
            smi = _canon(mol)
            if not smi or smi in seen_p:
                continue
            seen_p.add(smi)
            parents.append(smi)
            # Remap scores onto canonical keys (seed SMILES may be non-canonical).
            if smi in raw_scores:
                scores[smi] = float(raw_scores[smi])
            elif raw in raw_scores:
                scores[smi] = float(raw_scores[raw])

        prefer_set: set[str] = set()
        for raw in prefer_parents or []:
            mol = Chem.MolFromSmiles(raw)
            if mol is None:
                continue
            smi = _canon(mol)
            if smi:
                prefer_set.add(smi)

        focus_order = []
        for raw in focus_parents or []:
            mol = Chem.MolFromSmiles(raw)
            smi = _canon(mol) if mol is not None else None
            if smi and smi not in focus_order:
                focus_order.append(smi)
        prefer_set.update(focus_order)

        champion_set: set[str] = set()
        for raw in champion_parents or []:
            mol = Chem.MolFromSmiles(raw)
            if mol is None:
                continue
            smi = _canon(mol)
            if not smi:
                continue
            champion_set.add(smi)
            prefer_set.add(smi)
            # Ensure champion is actually enumerated even if missing from elites.
            if smi not in seen_p:
                seen_p.add(smi)
                parents.append(smi)
                if smi in raw_scores:
                    scores[smi] = float(raw_scores[smi])
                elif raw in raw_scores:
                    scores[smi] = float(raw_scores[raw])

        exclude: set[str] = set()
        for raw in exclude_smiles or []:
            if not isinstance(raw, str) or not raw.strip():
                continue
            mol = Chem.MolFromSmiles(raw)
            if mol is None:
                exclude.add(raw.strip())
                continue
            smi = _canon(mol)
            if smi:
                exclude.add(smi)

        # Champion / preferred (unused / new) parents first, then strongest dock.
        parents.sort(
            key=lambda s: (
                0 if s in champion_set else 1 if s in prefer_set else 2,
                scores.get(s, 0.0),
                s,
            )
        )

        # Same-Murcko elites near the run-best keep champion grow quota alive after
        # the exact peak's Me/F sites are exhausted / excluded.
        if champion_set:
            try:
                from rdkit.Chem.Scaffolds import MurckoScaffold
                from rdkit import Chem as _Chem

                def _murcko(smi: str) -> str | None:
                    mol = _Chem.MolFromSmiles(smi)
                    if mol is None:
                        return None
                    try:
                        return MurckoScaffold.MurckoScaffoldSmiles(mol=mol)
                    except Exception:
                        return None

                champ_murckos = {m for m in (_murcko(s) for s in champion_set) if m}
                family = [
                    s
                    for s in parents
                    if s not in champion_set and _murcko(s) in champ_murckos
                ]
                family.sort(key=lambda s: (scores.get(s, 0.0), s))
                for smi in family[:4]:
                    champion_set.add(smi)
                    prefer_set.add(smi)
            except Exception:
                pass

        shrink_kids: list[EnumEditChild] = []
        grow_kids: list[EnumEditChild] = []
        for parent in parents:
            modes = parent_edit_modes(
                parent,
                max_mw=max_mw,
                max_ha=max_ha,
                max_rot=max_rot,
                near_mw_slack=near_mw_slack,
                near_ha_slack=near_ha_slack,
            )
            # Ablation chemistry limits are huge (MW 2000 / HA 150), so "near wall"
            # shrink never fires — but champion Me/F sites exhaust quickly. Force
            # shrink→grow on champions so peak SAR can keep moving.
            if shrink_enabled and (
                "shrink" in modes or parent in champion_set or parent in focus_order
            ):
                shrink_kids.extend(
                    enumerate_shrinks_for_parent(
                        parent,
                        max_mw=max_mw,
                        max_ha=max_ha,
                        max_rot=max_rot,
                        max_depth=max_depth,
                    )
                )
            if "grow" in modes and grow_enabled:
                grow_kids.extend(
                    enumerate_grows_for_parent(
                        parent,
                        max_mw=max_mw,
                        max_ha=max_ha,
                        max_rot=max_rot,
                        include_f=True,
                    )
                )

        # Winning path (offline le142): shrink → grow_me/grow_f on in-limit shrinks.
        # include_f=True is required — the ≤−14.2 hits were shrink1_then_grow_f.
        if grow_enabled and shrink_kids:
            shrink_then_grow: list[EnumEditChild] = []
            for sk in shrink_kids:
                for gk in enumerate_grows_for_parent(
                    sk.smiles,
                    max_mw=max_mw,
                    max_ha=max_ha,
                    max_rot=max_rot,
                    include_f=True,
                ):
                    shrink_then_grow.append(
                        EnumEditChild(
                            smiles=gk.smiles,
                            parent=sk.parent,
                            edit=gk.edit,  # grow_me or grow_f
                            depth=sk.depth + 1,
                        )
                    )
            grow_kids.extend(shrink_then_grow)

        # Within each edit class: preferred parents first, then shallow edits of
        # strong parents. Prefer grow_me/grow_f equally (grow_f after shrink → −14.2).
        def sort_key(child: EnumEditChild) -> tuple:
            parent_score = scores.get(child.parent, 0.0)
            edit_rank = {"grow_me": 0, "grow_f": 0, "shrink": 1}.get(child.edit, 9)
            prefer_rank = 0 if child.parent in prefer_set else 1
            return (prefer_rank, edit_rank, child.depth, parent_score, child.smiles)

        shrink_ranked = sorted(shrink_kids, key=sort_key)
        grow_ranked = sorted(grow_kids, key=sort_key)

        # Reserve ~half the quota for grow (esp. grow_me) so shrink volume cannot
        # starve the Me-grow path that produced the in-limit −14 hit.
        grow_slots = n_children // 2 if (shrink_enabled and grow_enabled) else (
            n_children if grow_enabled else 0
        )
        shrink_slots = n_children - grow_slots

        def _take(
            pool: list[EnumEditChild],
            limit: int,
            seen_c: set[str],
        ) -> list[EnumEditChild]:
            out: list[EnumEditChild] = []
            for child in pool:
                if len(out) >= limit:
                    break
                if (
                    child.smiles in seen_c
                    or child.smiles in seen_p
                    or child.smiles in exclude
                ):
                    continue
                seen_c.add(child.smiles)
                out.append(child)
            return out

        seen_c: set[str] = set()
        focus_pick: list[EnumEditChild] = []
        for parent in focus_order[:n_children]:
            picked_edits = set()
            for kid in shrink_ranked + grow_ranked:
                if len(focus_pick) >= n_children or len(picked_edits) >= focus_distinct_edits:
                    break
                if kid.parent == parent and kid.edit not in picked_edits and kid.smiles not in seen_c:
                    focus_pick.append(kid)
                    picked_edits.add(kid.edit)
                    seen_c.add(kid.smiles)
        focus_shrinks = sum(kid.edit == "shrink" for kid in focus_pick)
        shrink_slots = min(max(0, shrink_slots - focus_shrinks), n_children - len(focus_pick))
        grow_slots = min(
            max(0, grow_slots - (len(focus_pick) - focus_shrinks)),
            n_children - len(focus_pick) - shrink_slots,
        )
        # Reserve grow slots for the run-best before general preferred ranking.
        n_champ_slots = max(0, min(int(champion_grow_slots), int(grow_slots)))
        champ_grow_pool = (
            [c for c in grow_ranked if c.parent in champion_set]
            if champion_set and n_champ_slots
            else []
        )
        grow_pick = _take(champ_grow_pool, n_champ_slots, seen_c)
        n_champ_picked = len(grow_pick)
        grow_pick.extend(_take(grow_ranked, max(0, grow_slots - len(grow_pick)), seen_c))
        shrink_pick = _take(shrink_ranked, shrink_slots, seen_c)
        # Backfill leftover slots from the other pool.
        leftover = n_children - len(focus_pick) - len(grow_pick) - len(shrink_pick)
        if leftover > 0:
            grow_pick.extend(_take(grow_ranked, leftover, seen_c))
            leftover = n_children - len(focus_pick) - len(grow_pick) - len(shrink_pick)
        if leftover > 0:
            shrink_pick.extend(_take(shrink_ranked, leftover, seen_c))

        # Emit grow first (controller merge order), then shrink — deterministic.
        children = focus_pick + grow_pick + shrink_pick

        status: Literal["ok", "empty"] = "ok" if children else "empty"
        return EnumEditPicks(
            tool=TOOL_NAME,
            arguments={
                **arguments,
                "n_parents": len(parents),
                "n_parents_preferred": sum(1 for p in parents if p in prefer_set),
                "n_parents_champion": sum(1 for p in parents if p in champion_set),
                "n_shrink_raw": len(shrink_kids),
                "n_grow_raw": len(grow_kids),
                "n_grow_picked": len(grow_pick) + len(focus_pick) - focus_shrinks,
                "n_shrink_picked": len(shrink_pick) + focus_shrinks,
                "n_focus_picked": len(focus_pick),
                "n_champion_grow_picked": n_champ_picked,
            },
            children=children,
            status=status,
        )
    except Exception as exc:
        return EnumEditPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type=type(exc).__name__,
        )
