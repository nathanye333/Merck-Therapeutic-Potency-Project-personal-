"""Have the QED-pen planner write edits against the finalized worker assignments."""

import json

from molecular_designer.designer import call_nrp_json, extract_json_object
from strategy_planner.strategist import sanitize_designer_instruction

from .nrp_llm_semaphore import delegate_next_nrp_timeout


def finalize_worker_instructions(workers, *, feedback, potency_ids, client, model):
    measured = {
        parent["candidate_id"]: {name: parent[name] for name in ("raw_f2", "qed", "score")}
        for parent in feedback.get("measured_potency_parents", [])
    }
    tasks = [{
        "worker_id": worker["worker_id"],
        "mode": worker["mode"],
        "parent_id": worker.get("seed_id"),
        "parent_smiles": worker.get("smiles"),
        "measured_parent": measured.get(worker.get("seed_id")),
        "potency_focus": worker.get("seed_id") in potency_ids,
        "existing_instruction": worker["instruction"],
    } for worker in workers]
    messages = [
        {"role": "system", "content": (
            "Write one specific chemistry hypothesis (up to 260 characters) per finalized worker for "
            "F2 drug discovery. Return only a JSON object mapping worker IDs to English instructions. "
            "Assignments, chemistry constraints and parent structures are fixed. Preserve local "
            "parent scaffolds and honor the existing worker objective. Potency-focused workers "
            "should test an actionable edit for stronger raw F2 while retaining QED. Distribute "
            "distinct edits across workers. Avoid SMILES, SMARTS and claims of measured improvement. "
            "The objective remains raw F2 + 10*(1-QED)."
        )},
        {"role": "user", "content": json.dumps({
            "recent_measured_f2": feedback.get("overall"),
            "measured_f2_by_generator": feedback.get("by_generator"),
            "workers": tasks,
        })},
    ]
    with delegate_next_nrp_timeout():
        result = call_nrp_json(client, model=model, messages=messages, temperature=0.2,
                               reasoning_effort="low", enable_thinking=False)
    updates = json.loads(extract_json_object(result.text))
    if not isinstance(updates, dict):
        raise ValueError("Final worker instructions must be a JSON object")
    applied = []
    for worker in workers:
        worker_id = worker["worker_id"]
        instruction = sanitize_designer_instruction(
            updates.get(worker_id), mode=worker["mode"], cap=260,
        )
        if instruction:
            worker["instruction"] = f"{worker['instruction']} {instruction}"
            applied.append(worker_id)
    return applied
