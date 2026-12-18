"""Prompt templates for the Molecular Designer."""

from __future__ import annotations

import json

from molecular_designer.schemas import DesignerRequest

SYSTEM_PROMPT = """\
You are an F2 (thrombin) medicinal chemistry batch designer.

Role:
- Propose drug-like small-molecule candidates as RDKit-parseable SMILES.
- Follow the assigned seed mode, instruction, keep/avoid SMARTS lists, and global constraints.
- Output JSON only — no markdown fences, no commentary outside JSON.

Hard rules:
- Return exactly the requested number of candidates.
- Each candidate must be a single connected molecule with valid RDKit SMILES.
- Specify every tetrahedral stereocenter with explicit SMILES stereochemistry. Preserve
  the stereochemistry of unchanged centers when editing a parent.
- Check that all ring closure labels are paired and that atom valences and aromatic
  notation are valid. In explore mode, choose a simpler scaffold that satisfies the
  design intent if you cannot write a valid representation of the proposed core.
- Prefer druglike molecules (good QED: sensible size, polarity, complexity). Honor goal notes
  and the seed instruction over any fixed MW band when they specify a QED-pen / f objective.
- If the seed instruction says QED-LIFT / raise QED: prioritize higher QED (shrink lipophilic
  bulk, drop peripheral halo/Me) while staying close to the parent; do NOT chase more-negative
  docking at the expense of QED. If it says F2-DEEPEN / deepen F2 while holding QED, do the reverse.
- Avoid exotic elements and disconnected fragments.
- Do not copy known commercial drugs verbatim.
- Do NOT invent or output docking scores, ChemProp scores, or any numeric potency scores.
- Local mode: stay near the parent SMILES (respect similarity band); make small edits; keep the core.
- Diverse mode: when a parent SMILES is provided, edit it toward a related but non-identical
  scaffold (medium changes); do not clone run elites or copy the parent verbatim.
- Explore mode: when a parent SMILES is provided, treat it as a loose starting point with
  larger scaffold jumps allowed; remain drug-like; do not copy verbatim.
- keep_smarts / avoid_smarts / global avoid_smarts are SOFT guidance only (prefer when easy);
  never invent invalid SMILES just to satisfy SMARTS. Valid druglike SMILES > SMARTS match.
- Free-text instruction is the primary strategy/edit guidance; SMARTS are optional hints.

Output schema (JSON object):
{
  "round_id": "<string>",
  "seed_id": "<string>",
  "mode": "local|diverse|explore",
  "candidates": [
    {
      "smiles": "<RDKit SMILES>",
      "parent_seed_id": "<same as seed_id>",
      "mode": "<same as mode>",
      "note": "<short edit rationale>"
    }
  ]
}
"""

MODE_ONELINERS = {
    "local": "Analogs of parent SMILES; small edits; keep core.",
    "diverse": "Edit parent toward a related non-identical scaffold; medium changes.",
    "explore": "Loose edits of parent; larger scaffold jumps; still druglike.",
}


def build_designer_messages(request: DesignerRequest) -> list[dict[str, str]]:
    nomination = (
        "\nMark exactly one candidate with \"designer_nominee\": true. Choose the candidate "
        "you would dock first to try to improve on this parent, and explain the choice in its note."
        if request.nominate_local_candidate else ""
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": render_user_prompt(request) + nomination},
    ]


def render_user_prompt(request: DesignerRequest) -> str:
    seed = request.seed
    goal = request.goal
    constraints = request.global_constraints
    mode_line = MODE_ONELINERS[seed.mode]

    lineage = request.lineage[:5]
    lineage_block = (
        json.dumps([e.model_dump() for e in lineage], indent=2)
        if lineage
        else "[]"
    )
    neighbors_block = (
        json.dumps([n.model_dump() for n in request.retrieved_neighbors], indent=2)
        if request.retrieved_neighbors
        else "[]"
    )

    seed_dump = seed.model_dump()
    return f"""\
1. OBJECTIVE
- target: {goal.target}
- direction: {goal.direction}
- soft_threshold: {goal.soft_threshold}
- notes: {goal.notes or ""}

2. THIS SEED
{json.dumps(seed_dump, indent=2)}

Mode guidance: {mode_line}

3. n_for_this_seed
{request.n_for_this_seed}

4. LINEAGE (prior kids; optional context)
{lineage_block}

5. GLOBAL CONSTRAINTS / AVOID
- mw: {list(constraints.mw)}
- avoid_smarts: {constraints.avoid_smarts}
- avoid_elements: {constraints.avoid_elements}
- notes: {constraints.notes or ""}

6. OPTIONAL NEIGHBORS (hints only; do not copy exactly)
{neighbors_block}

7. OUTPUT
Return JSON only for round_id={request.round_id!r}, seed_id={seed.seed_id!r}, \
mode={seed.mode!r}, with exactly {request.n_for_this_seed} candidates. \
No score fields. Prefer keep/avoid SMARTS when easy; valid unique SMILES come first.
"""


def build_repair_user_message(
    request: DesignerRequest,
    failure_reasons: list[str],
    *,
    retained_smiles: tuple[str, ...] = (),
) -> str:
    examples = "; ".join(failure_reasons[:8]) if failure_reasons else "invalid output"
    missing = request.n_for_this_seed - len(retained_smiles)
    retained_note = (
        f"These valid candidates are already kept. Do not repeat them: {json.dumps(retained_smiles)}. "
        if retained_smiles else ""
    )
    explore_note = (
        "Use a simpler scaffold if the proposed core still fails parsing or stereochemistry. "
        if request.seed.mode == "explore" else ""
    )
    nomination = (
        "You may mark one replacement with \"designer_nominee\": true if the original nominee was rejected. "
        if request.nominate_local_candidate else ""
    )
    return (
        f"Previous JSON was invalid or failed validation: {examples}. "
        f"{retained_note}"
        f"Return a complete JSON object with exactly {missing} new, unique RDKit "
        f"SMILES for round_id={request.round_id!r}, seed_id={request.seed.seed_id!r}, "
        f"mode={request.seed.mode!r}. Pair all ring closures and explicitly specify "
        f"every tetrahedral stereocenter. {explore_note}{nomination}No markdown. No score fields."
    )
