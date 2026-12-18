"""Lightweight chemotype tags + SAR instructions for local parent binding."""

from __future__ import annotations

from typing import Literal

from strategy_planner.schemas import EliteMolecule

ChemotypeTag = Literal[
    "cl_pyridazine",
    "of_ph",
    "of_pyr",
    "open_ring",
    "mef_stereo",
    "halo_naph",
    "other",
]

# Priority for sticky niches / alternate fills (first = most important to keep alive).
NICHE_PRIORITY: tuple[ChemotypeTag, ...] = (
    "cl_pyridazine",
    "of_ph",
    "of_pyr",
    "open_ring",
    "mef_stereo",
    "halo_naph",
)

_TAG_KEYWORDS: dict[ChemotypeTag, tuple[str, ...]] = {
    "cl_pyridazine": (
        "cl-pyridazine",
        "cl pyridazine",
        "cl-f-pyr",
        "clf-pyr",
        "chloropyrid",
        "ccc(cl)nc",
    ),
    "of_ph": ("of-ph", "of ph", "o-f-ph", "ortho-f phenyl", "fluorophenyl", "of-phenyl"),
    "of_pyr": ("of-pyr", "of pyr", "o-f-pyr", "ortho-f pyr", "fluoropyrid", "of-pyridine"),
    "open_ring": ("open-ring", "open ring", "vinylf", "vinyl-f", "diene linker", "me-diene"),
    "mef_stereo": ("mef", "me-f", "stereo", "methyl-f"),
    "halo_naph": ("halo-naph", "f-naph", "cl-naph", "naphthyl f"),
    "other": (),
}

_TAG_INSTRUCTIONS: dict[ChemotypeTag, str] = {
    "cl_pyridazine": (
        "Local SAR on Cl-pyridazine elite: net-HA0 aza / F-migrate ring↔naph; "
        "no grow-Me (MW headroom tight); keep Cl/F-pyridine contacts."
    ),
    "of_ph": (
        "Local SAR on oF-Ph twin: F-migrate / aza / constant-HA halogen trades; "
        "preserve oF-phenyl + fused core; do not copy Cl-pyridazine edits blindly."
    ),
    "of_pyr": (
        "Local SAR on oF-pyridine twin: F-migrate / aza / regio on pyridine; "
        "preserve oF-pyridine pharmacophore; avoid random Me adds."
    ),
    "open_ring": (
        "Local SAR on open-ring vinylF/Me-diene lead: tighten linker toward −15.5 "
        "without reclosing to illegal HA37; F-migrate vinyl↔naph; assigned stereo only."
    ),
    "mef_stereo": (
        "Local SAR on MeF-stereo elite: keep assigned @@/@; net-HA0 aza/F-migrate; "
        "do not drop stereo or grow-Me past limits."
    ),
    "halo_naph": (
        "Local SAR on halo-naph lineage: F/Cl migrate on naph vs headgroup; "
        "net-HA0 preferred; preserve fused contacts."
    ),
    "other": (
        "Local SAR on this parent: net-HA0 aza / halo-migrate / ring-contract; "
        "preserve the productive core; avoid copying an unrelated chemotype."
    ),
}


def tag_chemotype(smiles: str | None) -> ChemotypeTag:
    """Heuristic tag from SMILES substrings (canonical isomeric OK)."""
    if not smiles:
        return "other"
    s = smiles

    # Cl + F pyridine head (project jargon: Cl-pyridazine), e.g. ccc(Cl)nc6F / ccc(Cl)nc3F.
    if ("ccc(Cl)nc" in s or "cc(Cl)nc" in s or "c(Cl)nc" in s) and "F" in s:
        return "cl_pyridazine"

    # oF-pyridine head: ncccc6F / cnccc6F (no Cl) — before open-ring (fused rings also have C=CC).
    if "ncccc6F" in s or "cnccc6F" in s or "c6ncccc6F" in s:
        return "of_pyr"

    # oF-phenyl head: ccccc6F / cccc6F without pyridine N in that ring.
    if "ccccc6F" in s or ("cccc6F" in s and "ncccc" not in s and "cnccc" not in s):
        if "Cl" not in s:
            return "of_ph"

    # MeF-pyridine stereo / MeF head.
    if "Cc1nc(F)" in s or "nc(F)ccc" in s:
        return "mef_stereo"

    # Open-ring vinylF linker (acyclic chain) or Me-diene — not fused C=CC=C(F)C rings.
    if (
        "C=CC=C(F)CCC" in s
        or "C=CC=C(F)CC" in s
        or "CC(F)=CC=CCC" in s
        or "C1C=CC=CC2" in s
    ):
        return "open_ring"

    if "ccc(F)cc" in s or "ccc(Cl)cc" in s:
        return "halo_naph"
    return "other"


def instruction_matches_chemotype(instruction: str | None, tag: ChemotypeTag) -> bool:
    """True if instruction already references this chemotype."""
    if not instruction or not instruction.strip():
        return False
    low = instruction.lower()
    # Always rewrite blanketing / stance stubs.
    if "multi-lineage cap" in low:
        return False
    if low.startswith("strategist diversify") or low.startswith("strategist exploit"):
        return False
    keys = _TAG_KEYWORDS.get(tag) or ()
    if tag == "other":
        conflicting = (
            "cl-pyridazine",
            "cl-f-pyr",
            "open-ring",
            "open ring",
            "of-ph",
            "of-pyr",
            "vinylf",
        )
        return not any(c in low for c in conflicting)
    return any(k in low for k in keys)


def instruction_for_chemotype(tag: ChemotypeTag) -> str:
    return _TAG_INSTRUCTIONS.get(tag, _TAG_INSTRUCTIONS["other"])


def chemotype_preferred_elites(
    elite_pool: list[EliteMolecule] | None,
) -> list[EliteMolecule]:
    """Best-scoring elite per priority chemotype (for sticky niches / alternates)."""
    if not elite_pool:
        return []
    best: dict[ChemotypeTag, EliteMolecule] = {}
    for elite in elite_pool:
        tag = tag_chemotype(elite.smiles)
        if tag == "other":
            continue
        prev = best.get(tag)
        if prev is None:
            best[tag] = elite
            continue
        prev_dock = float(prev.dock) if prev.dock is not None else float("inf")
        dock = float(elite.dock) if elite.dock is not None else float("inf")
        if dock < prev_dock:
            best[tag] = elite
    out: list[EliteMolecule] = []
    for tag in NICHE_PRIORITY:
        if tag in best:
            out.append(best[tag])
    return out
