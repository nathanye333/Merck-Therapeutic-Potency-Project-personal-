"""Sample raw ChemProp rank bands using only unused follow-up docking slots."""

import math

from rdkit.Chem import QED

from docking_selection.fingerprints import max_similarity


def swap_overflow_probes(selection, report, *, pool, reserved, selector, main_limit,
                         unused_followup, round_id, prior_best):
    """Build on the original portfolio order, replacing overflow picks one at a time."""
    protected = max(6, main_limit - unused_followup)
    requested = max(0, min(2, unused_followup, len(selection) - protected))
    audit = {"requested": requested, "protected_portfolio_slots": protected,
             "prior_run_best": prior_best, "swaps": []}
    if not requested:
        return selection, audit

    fp = selector.fingerprinter
    indexed = {row["candidate_id"]: row for row in pool}
    ranked = {row["candidate_id"]: row for row in report["ranked"]}
    original_ids = {row["candidate_id"] for row in selection}
    predictions = []
    for cid in ranked.keys() & indexed.keys():
        raw = indexed[cid]["prediction"].get("raw_docking_score")
        if isinstance(raw, (int, float)) and math.isfinite(raw):
            predictions.append((raw, cid))
    predictions.sort()

    bands = {"middle": [], "lower": []}
    for rank, (raw, cid) in enumerate(predictions, 1):
        fraction = (rank - 0.5) / len(predictions)
        if cid in original_ids or not 0.35 <= fraction < 0.90:
            continue
        band = "middle" if fraction < 0.65 else "lower"
        smiles = indexed[cid]["canonical_smiles"]
        scaffold = ranked[cid]["scaffold"]
        if not scaffold:
            continue
        qed = float(QED.qed(fp.mol(smiles)))
        if qed >= 0.70:
            bands[band].append((cid, smiles, scaffold, qed, raw, rank))

    chosen = list(selection)
    order = ("middle", "lower") if round_id % 2 == 0 else ("lower", "middle")
    for band in order:
        index = len(chosen) - 1 - len(audit["swaps"])
        if len(audit["swaps"]) >= requested:
            break
        anchors = [
            fp.fingerprint(indexed[pick["candidate_id"]]["canonical_smiles"])
            for i, pick in enumerate(chosen) if i != index
        ] + [fp.fingerprint(smiles) for smiles in reserved]
        scaffolds = {ranked[pick["candidate_id"]]["scaffold"] for i, pick in enumerate(chosen) if i != index}
        scaffolds.update(fp.scaffold(smiles, generic=True) for smiles in reserved)
        used = {row["candidate_id"] for row in chosen}
        candidates = []
        for cid, smiles, scaffold, qed, raw, rank in bands[band]:
            if cid in used or scaffold in scaffolds:
                continue
            similarity = max_similarity(fp.fingerprint(smiles), anchors)
            if similarity <= selector.config.max_similarity:
                candidates.append((similarity, -qed, rank, cid, scaffold, raw))
        if not candidates:
            continue
        similarity, neg_qed, rank, cid, scaffold, raw = min(candidates)
        replaced = chosen[index]["candidate_id"]
        chosen[index] = {
            "candidate_id": cid,
            "reason": f"chemprop_overflow_probe | {band} | raw_rank={rank}/{len(predictions)}",
        }
        audit["swaps"].append({
            "candidate_id": cid, "replaced_candidate_id": replaced, "portfolio_slot": index + 1,
            "rank_band": band,
            "raw_rank": rank, "rank_pool_size": len(predictions), "predicted_raw_f2": raw,
            "scaffold": scaffold, "qed": -neg_qed, "nearest_selected_similarity": similarity,
        })
        ranked[replaced].update(selected=False, slot=None, blocked_by="replaced_by_overflow_probe")
        ranked[cid].update(selected=True, slot=index + 1, blocked_by=None, utility=None)
    report["selected"] = [row["candidate_id"] for row in chosen]
    return chosen, audit
