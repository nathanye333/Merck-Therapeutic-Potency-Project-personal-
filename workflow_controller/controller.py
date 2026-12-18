"""Part 4: coordinate components, checkpoints, and the docking budget.

Start with run_round() for setup/recovery, then _execute_round() for the pipeline.
Each stage calls an adapter from Components; this module owns execution policy.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from functools import partial
from pathlib import Path
import csv
import json
import re
import threading
import time
from typing import Callable

from .contracts import Components, Measurement, RoundConfig
from .reporting import export_results
from .state import ExperimentStore, digest, encode, now, run_lock, write_json


def molecule_id(canonical_smiles):
    """Give the same standardized structure the same ID across rounds."""
    return "mol_" + digest(canonical_smiles)[:24]


_HYP_PARENT_SMILES_RE = re.compile(
    r"(?:^|\|)(?:parent_a|parent_b|parent)=([^|]+)"
)
_HYP_PARENT_IDS_RE = re.compile(r"(?:^|\|)parent_ids=([^|]+)")


def _tool_child_parent_smiles(child: dict) -> list[str]:
    """Parent SMILES carried on tool children (single or crossover pair)."""
    if child.get("parent_smiles"):
        return list(child["parent_smiles"])
    out: list[str] = []
    for key in ("parent", "parent_a", "parent_b"):
        value = child.get(key)
        if isinstance(value, str) and value.strip():
            out.append(value.strip())
    return out


def _proposal_parent_ids(proposal: dict | None) -> set[str]:
    """Collect parent molecule IDs from parent_id, parent_ids, or hypothesis."""
    ids: set[str] = set()
    if not isinstance(proposal, dict):
        return ids
    parent = proposal.get("parent_id")
    if isinstance(parent, str) and parent:
        ids.add(parent)
    extra = proposal.get("parent_ids")
    if isinstance(extra, (list, tuple)):
        for item in extra:
            if isinstance(item, str) and item:
                ids.add(item)
    hyp = proposal.get("hypothesis")
    if isinstance(hyp, str) and hyp:
        match = _HYP_PARENT_IDS_RE.search(hyp)
        if match:
            for part in match.group(1).split(","):
                token = part.strip()
                if token:
                    ids.add(token)
        for match in _HYP_PARENT_SMILES_RE.finditer(hyp):
            smi = match.group(1).strip()
            if smi:
                ids.add(molecule_id(smi))
    return ids


def _notify(progress, message, **event):
    """Keep terminal output optional and separate from persisted experiment state."""
    if progress is not None:
        if hasattr(progress, "event"):
            progress.event(message, **event)
        else:
            progress(message)


class _SerialProgress:
    """Serialize progress callbacks when docking runs on a thread pool."""

    def __init__(self, inner):
        self._inner = inner
        self._lock = threading.Lock()

    def event(self, message, **kwargs):
        with self._lock:
            _notify(self._inner, message, **kwargs)

    def __call__(self, message):
        self.event(message)


def _dock_max_workers(docker) -> int:
    raw = getattr(docker, "max_workers", 1)
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return 1
    return max(1, n)


def _dock_shortlist(store, rid, config, components, selected, by_id, run_dir, stage, progress=None):
    """Dock the selected shortlist, optionally in parallel via ``docker.max_workers``."""
    total = len(selected)
    workers = min(_dock_max_workers(components.docker), total) if total else 1
    _notify(progress, f"[5/5] Docking: molecules selected: {total}"
            + (f" · workers={workers}" if workers > 1 else "") + ".",
            kind="docking", total=total)
    if total == 0:
        return

    serial = _SerialProgress(progress) if progress is not None and workers > 1 else progress

    def one(index, selection):
        candidate = by_id[selection["candidate_id"]]
        result = stage(
            f"docking:{candidate['candidate_id']}",
            lambda candidate=candidate: _dock(store, config, components, candidate, run_dir, serial),
            label=f"Docking {index}/{total}",
        )
        _notify(serial, f"Docking {index}/{total} result: {result['status'] if result else 'skipped'}.")
        return result

    if workers <= 1:
        for index, selection in enumerate(selected, 1):
            one(index, selection)
        return

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, index, selection) for index, selection in enumerate(selected, 1)]
        try:
            for fut in as_completed(futures):
                fut.result()
        except BaseException:
            for fut in futures:
                fut.cancel()
            # Let in-flight docks finish (or fail) so subprocess cleanup in dock() can run.
            for fut in futures:
                try:
                    fut.result()
                except BaseException:
                    pass
            raise


def _effective_backtrack_max_fraction(planner_settings: dict, prev_dir: Path | None) -> float:
    """Config default, optionally overridden by prior-round strategist knob_deltas."""
    base = float(planner_settings.get("backtrack_max_fraction", 0.5))
    if prev_dir is None:
        return base
    path = prev_dir / "strategy_decision.json"
    if not path.is_file():
        return base
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        deltas = (payload or {}).get("knob_deltas") or {}
        raw = deltas.get("backtrack_max_fraction")
        if raw is None:
            return base
        from strategy_planner.strategist import KNOB_BOUNDS

        lo, hi = KNOB_BOUNDS["backtrack_max_fraction"]
        return float(max(lo, min(hi, float(raw))))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return base


def _stage(store, rid, name, action, *, progress=None, label=None, detail=None):
    """Reuse a completed checkpoint, or call action and save its result."""
    previous = store.stage(rid, name)
    if previous and previous["status"] == "completed":
        if label:
            _notify(progress, f"{label}: using saved results.", kind="stage", stage=name,
                    state="saved", payload=previous["payload"])
        return previous["payload"]
    if label:
        _notify(progress, f"{label}: running...", kind="stage", stage=name, state="running", detail=detail)
    store.set_stage(rid, name, "running", {})
    started = time.monotonic()
    try:
        result = action()
        encode(result)  # Validate serializability before accepting the stage.
        store.set_stage(rid, name, "completed", result)
        if label:
            elapsed = time.monotonic() - started
            _notify(progress, f"{label}: finished in {elapsed:.1f}s.", kind="stage", stage=name,
                    state="done", payload=result, seconds=elapsed)
        return result
    except BaseException as exc:
        store.set_stage(rid, name, "failed", {"error_type": type(exc).__name__})
        if label:
            status = "interrupted" if isinstance(exc, (KeyboardInterrupt, SystemExit)) else "failed"
            _notify(progress, f"{label}: {status} ({type(exc).__name__}).", kind="stage", stage=name,
                    state="failed", detail=f"{status}: {type(exc).__name__}")
        raise
    finally:
        store.event(rid, "stage_runtime", {"stage": name, "seconds": time.monotonic() - started})


def _generate(component, context, directory, limit, progress=None):
    # Count request reservations only for the two NRP adapters, which disable SDK
    # retries. Existing request files belong to earlier invocations of this round.
    nrp = component.signature.get("backend") in {"nrp_chat_completions_v1", "team_molecular_designer_v1"}
    before = set(directory.rglob("request.json")) if nrp and progress else set()
    if nrp and before:
        _notify(progress, "NRP: checking saved responses before any new request.")
    try:
        result = component.generate(context, directory)
    finally:
        if nrp and progress:
            new = len(set(directory.rglob("request.json")) - before)
            _notify(progress, f"New NRP request attempts this invocation: {new}.", kind="usage", calls=new)
    if not isinstance(result, dict) or not isinstance(result.get("proposals"), list):
        raise ValueError("Generator must return a proposals list")
    if len(result["proposals"]) > limit:
        raise ValueError("Generator exceeded the proposal limit")
    return result


def _screen(proposals, chemistry, known, *, docked_ids=None):
    """Keep one record per proposal, including invalid, filtered, and duplicate inputs.

    ``known`` is the full molecule ledger (parent_id must already be registered).
    Duplicates are only molecules that already consumed a docking attempt
    (``docked_ids``); undocked leftovers may be re-proposed and re-scored.
    Within-batch SMILES repeats are still treated as duplicates.
    """
    known_ids = set(known)
    rows, seen = [], set(docked_ids if docked_ids is not None else known_ids)
    allowed = {"smiles", "parent_id", "hypothesis"}
    optional = {"parent_ids"}
    for ordinal, proposal in enumerate(proposals, 1):
        row = {"proposal_id": f"proposal_{ordinal:04d}", "proposal": proposal,
               "candidate_id": None, "canonical_smiles": None, "eligible": False,
               "status": "invalid", "reasons": [], "properties": {}}
        # Optional: parent_ids (multi-parent tools), generation_source (tool provenance).
        keys = set(proposal) if isinstance(proposal, dict) else set()
        extra_ok = {"parent_ids", "generation_source", "designer_nominee", "search_mode"}
        if (
            not isinstance(proposal, dict)
            or not allowed.issubset(keys)
            or (keys - allowed - optional - extra_ok)
            or ("search_mode" in proposal and proposal["search_mode"] not in ("local", "diverse", "explore"))
            or ("designer_nominee" in proposal and type(proposal["designer_nominee"]) is not bool)
            or (
                "generation_source" in proposal
                and (
                    not isinstance(proposal["generation_source"], str)
                    or not proposal["generation_source"]
                )
            )
        ):
            row["reasons"] = ["proposal_schema_invalid"]
        elif (not isinstance(proposal["hypothesis"], str) or len(proposal["hypothesis"]) > 2000
              or (proposal["parent_id"] is not None
                  and (not isinstance(proposal["parent_id"], str) or proposal["parent_id"] not in known_ids))
              or (
                  proposal.get("parent_ids") is not None
                  and (
                      not isinstance(proposal.get("parent_ids"), list)
                      or not all(
                          isinstance(p, str) and p in known_ids
                          for p in (proposal.get("parent_ids") or [])
                      )
                  )
              )):
            row["reasons"] = ["invalid_hypothesis_or_unknown_parent"]
        else:
            try:
                result = chemistry.screen(proposal["smiles"])
                cid = molecule_id(result["canonical_smiles"])
                row.update(result)
                row["candidate_id"] = cid
                row["status"] = "eligible" if result["eligible"] else "filtered"
                if cid in seen:
                    row.update(status="duplicate", eligible=False,
                               reasons=[*result["reasons"], "duplicate_molecule"])
                seen.add(cid)
            except ValueError as exc:
                # Chemistry errors contain only fixed validation messages, never API exceptions.
                row["reasons"] = [str(exc)]
        rows.append(row)
    return rows


def _iter_local_parent_refs(seeds, plan_payload=None):
    """Yield registered seed and worker parent references."""
    for seed in seeds or []:
        if not isinstance(seed, dict):
            continue
        sid = seed.get("candidate_id")
        smi = seed.get("canonical_smiles") or seed.get("smiles")
        if isinstance(sid, str) and isinstance(smi, str) and smi.strip():
            yield {"seed_id": sid, "smiles": smi}
    workers = (plan_payload or {}).get("workers") or []
    routes = ((plan_payload or {}).get("meta") or {}).get("scaffold_worker_routes") or {}
    for worker in workers:
        if not isinstance(worker, dict):
            continue
        # Local (incl. niche-local) workers emit parent_id=seed_id for their children.
        if worker.get("mode") != "local" and routes.get(worker.get("worker_id")) not in {
            "scaffold_hop_parent", "scaffold_redesign",
        }:
            continue
        sid = worker.get("seed_id")
        smi = worker.get("smiles")
        if isinstance(sid, str) and isinstance(smi, str) and smi.strip():
            yield {"seed_id": sid, "smiles": smi}


def _measured_scaffold_redesign_parent(attempts, rid, best, metric, fingerprint, *, retired):
    if best is None:
        return None
    candidates = []
    for attempt in attempts:
        cid = attempt["candidate_id"]
        if (not rid - 8 <= attempt["round_id"] < rid or attempt.get("status") != "completed"
                or attempt.get("is_synthetic") or cid in retired):
            continue
        raw = (attempt.get("measurement") or {}).get("score")
        smiles = attempt.get("canonical_smiles")
        if raw is None or raw > best + 0.75 or not smiles:
            continue
        qed = metric.qed_of(smiles)
        score = metric.from_docking(raw, qed=qed)
        if score <= best + 0.75 and fingerprint.scaffold(smiles, generic=True):
            candidates.append({"candidate_id": cid, "smiles": smiles, "raw_f2": raw, "qed": qed,
                               "score": score, "measured_round": attempt["round_id"]})
    return min(candidates, key=lambda row: (row["score"], -row["measured_round"], row["candidate_id"]), default=None)


def _assign_scaffold_workers(payload, hop_parents, *, redesign_parent=None):
    """Assign independent exploration and optional scaffold redesign or retrieval."""
    if payload.get("stop"):
        return
    explorers = [worker for worker in payload["workers"] if worker["mode"] == "explore"]
    direct_workers = explorers[:min(2, max(1, len(explorers) - bool(hop_parents)))]
    routes = {}
    for worker in direct_workers:
        worker.update(
            seed_id=None, smiles=None, dock=None, chemprop=None, keep_smarts=[],
            sim_to_parent=None,
            instruction=(
                "Design new ring scaffolds for F2 from scratch. Use different ring connectivity "
                "across your proposals and balance QED with docking potency. Avoid small edits "
                "of the retrieved neighbors and follow the chemistry and stereochemistry limits."
            ),
        )
        routes[worker["worker_id"]] = "de_novo_scaffold"
    if redesign_parent and len(direct_workers) > 1:
        worker = direct_workers[1]
        worker.update(
            seed_id=redesign_parent["candidate_id"], smiles=redesign_parent["smiles"],
            dock=redesign_parent["raw_f2"], sim_to_parent=[0.25, 0.70],
            instruction=(
                f"Redesign the core of this in-run parent (measured raw F2 {redesign_parent['raw_f2']:.2f}, "
                f"QED {redesign_parent['qed']:.3f}). Preserve one recognizable feature such as a polar group "
                "and its placement, and name the feature in your note. Change core ring connectivity, "
                "using different redesigns across proposals. If a draft retains the same core, try one replacement "
                "before returning it. Substituent swaps alone do not change the core. "
                "Retain docking potential and QED and specify all stereocenters."
            ),
        )
        routes[worker["worker_id"]] = "scaffold_redesign"
        payload["meta"]["scaffold_redesign_parent"] = redesign_parent
    for worker, parent in zip(explorers[len(direct_workers):len(direct_workers) + 2], hop_parents):
        worker.update(
            seed_id=molecule_id(parent["smiles"]), smiles=parent["smiles"],
            dock=parent.get("dock"), chemprop=None, keep_smarts=[], sim_to_parent=[0.25, 0.65],
            instruction=(
                "Use this distant scaffold as a starting point. Generate new molecules from this "
                "family and vary substituents or ring connectivity to improve QED and F2 docking. "
                "Specify all stereocenters and avoid returning the starting molecule."
            ),
        )
        routes[worker["worker_id"]] = "scaffold_hop_parent"
    payload["meta"]["scaffold_worker_routes"] = routes


def _filter_scaffold_redesigns(proposals, parent, fingerprint):
    parent_family = fingerprint.scaffold(parent["smiles"], generic=True)
    kept = []
    for proposal in proposals:
        if proposal.get("generation_source") == "scaffold_redesign":
            try:
                family = fingerprint.scaffold(proposal["smiles"], generic=True)
            except (ValueError, RuntimeError):
                continue
            if not family or family == parent_family:
                continue
        kept.append(proposal)
    return kept


def _register_local_parents(store, chemistry, *, seeds, plan_payload=None, progress=None):
    """Put planned local parents into the molecule ledger before screening.

    Starter seeds are registered at round start. Niche/backtrack elites used as
    local parents are not, so Designer local edits with those ``parent_id``s were
    rejected as ``invalid_hypothesis_or_unknown_parent``. Parents may be ineligible
    under current limits (e.g. oversize); still register them so lineage checks pass.
    """
    known = set(store.molecule_ids())
    registered = 0
    for ref in _iter_local_parent_refs(seeds, plan_payload):
        sid = ref["seed_id"]
        if sid in known:
            continue
        try:
            row = chemistry.screen(ref["smiles"])
        except ValueError:
            continue
        cid = molecule_id(row["canonical_smiles"])
        store.add_molecule(
            0,
            {**row, "candidate_id": cid, "role": "parent"},
        )
        known.add(cid)
        registered += 1
        # Keep planner seed_id accepted even if canonicalization drifts the hash.
        if sid != cid and sid not in known:
            store.add_molecule(
                0,
                {**row, "candidate_id": sid, "role": "parent_alias"},
            )
            known.add(sid)
            registered += 1
    if registered:
        _notify(
            progress,
            f"Registered {registered} local parent molecule(s) for screening.",
        )
    return registered


ENUM_ROOTS_USED_FILE = "enum_roots_used.json"


def _load_enum_roots_used(run_dir: Path) -> set[str]:
    path = Path(run_dir) / ENUM_ROOTS_USED_FILE
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    roots = data.get("smiles") if isinstance(data, dict) else data
    if not isinstance(roots, list):
        return set()
    return {s for s in roots if isinstance(s, str) and s.strip()}


def _save_enum_roots_used(run_dir: Path, roots: set[str]) -> None:
    write_json(
        Path(run_dir) / ENUM_ROOTS_USED_FILE,
        {"smiles": sorted(roots)},
    )


def _prev_round_dock_smiles(prev_dir: Path | None) -> list[str]:
    """SMILES docked last round — preferred fresh enum roots."""
    if prev_dir is None:
        return []
    path = Path(prev_dir) / "docking_ranking.csv"
    if not path.is_file():
        return []
    import csv

    out: list[str] = []
    seen: set[str] = set()
    try:
        for row in csv.DictReader(path.open(encoding="utf-8")):
            smi = row.get("smiles") or row.get("canonical_smiles")
            if isinstance(smi, str) and smi.strip() and smi not in seen:
                seen.add(smi)
                out.append(smi)
    except OSError:
        return []
    return out


def _known_smiles_for_enum(run_dir: Path, store: ExperimentStore) -> set[str]:
    """Structures already docked — exclude from enum children.

    Undocked leftovers may be re-emitted so they can compete for a dock slot again.
    ``run_dir`` is unused (kept for call-site compatibility).
    """
    del run_dir
    known: set[str] = set()
    for attempt in store.attempts():
        smi = attempt.get("canonical_smiles") if isinstance(attempt, dict) else None
        if isinstance(smi, str) and smi.strip():
            known.add(smi)
    return known


def _prefer_enum_parents(
    *,
    elite_smiles: list[str],
    seed_smiles: list[str],
    new_docks: list[str],
    used_roots: set[str],
) -> list[str]:
    """Unused new docks / elites first; fall back to used roots only if needed."""
    prefer: list[str] = []
    seen: set[str] = set()
    for smi in list(new_docks) + list(elite_smiles) + list(seed_smiles):
        if not isinstance(smi, str) or not smi.strip() or smi in seen:
            continue
        seen.add(smi)
        if smi not in used_roots:
            prefer.append(smi)
    return prefer


def _enum_grow_me_hypothesis(row: dict) -> bool:
    """True when scored candidate is enum grow_me or grow_f (incl. shrink→grow)."""
    proposal = row.get("proposal") if isinstance(row, dict) else None
    if isinstance(proposal, dict) and proposal.get("generation_source", "enum_edits") != "enum_edits":
        return False
    hyp = proposal.get("hypothesis") if isinstance(proposal, dict) else None
    if not isinstance(hyp, str):
        return False
    return hyp.startswith("enum_edits|edit=grow_me") or hyp.startswith(
        "enum_edits|edit=grow_f"
    )


def _hypothesis_parent_smiles(hypothesis: str | None) -> str | None:
    if not isinstance(hypothesis, str) or not hypothesis:
        return None
    match = _HYP_PARENT_SMILES_RE.search(hypothesis)
    if not match:
        return None
    parent = match.group(1).strip()
    return parent or None


def _archive_champion_smiles(prev_dir: Path | None) -> str | None:
    """Live-docked run-best SMILES from elites.json (ignore ChemProp)."""
    if prev_dir is None or not prev_dir.is_dir():
        return None
    elites_path = prev_dir / "elites.json"
    if not elites_path.is_file():
        return None
    try:
        payload = json.loads(elites_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return None
    best: tuple[float, str] | None = None
    for member in payload.get("members") or []:
        if not isinstance(member, dict) or not member.get("smiles"):
            continue
        try:
            score = float(member.get("score"))
        except (TypeError, ValueError):
            continue
        smi = str(member["smiles"])
        if best is None or score < best[0]:
            best = (score, smi)
    return best[1] if best else None


def _peak_family_parents(
    prev_dir: Path | None,
    champion_smiles: str | None,
    *,
    n: int = 4,
) -> list[str]:
    """Best same-Murcko docks from prior ranking (near-hits with open grow sites)."""
    if (
        prev_dir is None
        or not prev_dir.is_dir()
        or not isinstance(champion_smiles, str)
        or not champion_smiles.strip()
        or n < 1
    ):
        return []
    try:
        from rdkit import Chem
        from rdkit.Chem.Scaffolds import MurckoScaffold
    except Exception:
        return []
    champ = champion_smiles.strip()
    mol = Chem.MolFromSmiles(champ)
    if mol is None:
        return []
    try:
        peak_m = MurckoScaffold.MurckoScaffoldSmiles(mol=mol)
    except Exception:
        return []
    ranking_path = prev_dir / "docking_analysis.json"
    if not ranking_path.is_file():
        return []
    try:
        payload = json.loads(ranking_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return []
    scored: list[tuple[float, str]] = []
    seen = {champ}
    for row in payload.get("ranking") or []:
        if not isinstance(row, dict):
            continue
        smi = row.get("smiles")
        if not isinstance(smi, str) or not smi or smi in seen:
            continue
        try:
            score = float(row.get("score"))
        except (TypeError, ValueError):
            continue
        child = Chem.MolFromSmiles(smi)
        if child is None:
            continue
        try:
            if MurckoScaffold.MurckoScaffoldSmiles(mol=child) != peak_m:
                continue
        except Exception:
            continue
        seen.add(smi)
        scored.append((score, smi))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [smi for _, smi in scored[:n]]


def _pick_enum_grow_me_docks(
    scored: list,
    n: int,
    *,
    prefer_parents: set[str] | None = None,
) -> list[dict]:
    """Reserve enum grow_me/grow_f kids for docking (bypass diversity).

    Prefer parents (archive champion) beat ChemProp ranking so peak SAR is
    not starved by optimistic sulfonamide/tool-chain predictions.
    Includes shrink→grow_f children — the path that produced in-limit ≤−14.2.
    Returns selection rows ``{candidate_id, reason}``. Soft-empty when none qualify.
    """
    if n < 1:
        return []
    prefer = {p for p in (prefer_parents or set()) if isinstance(p, str) and p}
    pool = []
    for row in scored:
        if not isinstance(row, dict) or not _enum_grow_me_hypothesis(row):
            continue
        cid = row.get("candidate_id")
        if not isinstance(cid, str) or not cid:
            continue
        pred = row.get("prediction") or {}
        try:
            score = float(pred.get("score"))
        except (TypeError, ValueError):
            continue
        proposal = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
        hyp = proposal.get("hypothesis") if isinstance(proposal, dict) else None
        parent = _hypothesis_parent_smiles(hyp)
        prefer_rank = 0 if parent and parent in prefer else 1
        pool.append((prefer_rank, score, cid, parent))
    pool.sort(key=lambda t: (t[0], t[1], t[2]))  # champion parent, then ChemProp
    out = []
    for prefer_rank, score, cid, parent in pool[:n]:
        tag = "champion_parent" if prefer_rank == 0 else "chemprop"
        out.append({
            "candidate_id": cid,
            "reason": (
                f"enum_grow_me_reserve | predicted={score:.3f} | {tag}"
                + (f" | parent={parent[:40]}" if parent else "")
            ),
        })
    return out


def _pick_plateau_enum_docks(scored: list, n: int) -> list[dict]:
    """Reserve a shrink probe, preferring grow edits from different parents."""
    shrinks = []
    for row in scored:
        proposal = row.get("proposal") or {}
        hypothesis = proposal.get("hypothesis") or ""
        if not hypothesis.startswith("enum_edits|edit=shrink|"):
            continue
        score = _row_rank_score(row, use_predicted_f=False, weight=10.0)
        if score is not None:
            shrinks.append((score, row["candidate_id"], _hypothesis_parent_smiles(hypothesis)))
    selected = []
    used_parents = set()
    if n > 0 and shrinks:
        score, cid, parent = min(shrinks, key=lambda item: (item[0], item[1]))
        selected.append({"candidate_id": cid, "reason": f"enum_shrink_reserve | predicted={score:.3f}"})
        if parent:
            used_parents.add(parent)
    by_id = {row["candidate_id"]: row for row in scored}
    same_parent = []
    for pick in _pick_enum_grow_me_docks(scored, n=len(scored)):
        if len(selected) >= n:
            break
        parent = _hypothesis_parent_smiles(by_id[pick["candidate_id"]]["proposal"]["hypothesis"])
        if parent and parent not in used_parents:
            selected.append(pick)
            used_parents.add(parent)
        elif parent:
            same_parent.append(pick)
    if len(selected) < n and same_parent:
        selected.append(same_parent[0])
    return selected


def _qed_plateau_active(settings, rsi):
    return (
        settings.get("display_score") == "f2_qed_pen"
        and settings.get("qed_plateau_followup")
        and rsi >= max(
            int(settings.get("qed_polish_rounds") or 6) + 1,
            int(settings.get("qed_plateau_followup_min_rsi") or settings.get("plateau_deepen_max_rsi") or 12),
        )
    )


def _qed_repeating_parents(run_dir, rid, attempts):
    """Retire a parent after two assigned rounds dominated by previously docked children."""
    recent = {}
    retired = {}
    for round_id in range(rid - 1, 0, -1):
        directory = run_dir / f"round_{round_id:03d}"
        try:
            report = json.loads((directory / "docking_analysis.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        followup = (report.get("selection") or {}).get("qed_plateau_followup")
        if followup is not None:
            if not retired:
                retired = dict(followup.get("retired_parents") or {})
            if round_id >= rid - 2:
                recent[round_id] = (directory, report, followup)
            else:
                break
        if round_id == rid - 2 and len(recent) == 2:
            break
    if len(recent) < 2:
        return retired

    attempted_before = {}
    for attempt in attempts:
        cid = attempt["candidate_id"]
        attempted_before[cid] = min(attempt["round_id"], attempted_before.get(cid, rid))
    evidence = {}
    for round_id, (directory, report, followup) in recent.items():
        assigned = {parent["candidate_id"] for parent in followup.get("parents") or []} - retired.keys()
        productive = {
            row.get("parent_id") for row in report.get("ranking") or []
            if row.get("baseline_source") == "docked_in_run" and (row.get("parent_improvement") or 0) > 0
        }
        assigned -= productive
        total, repeats = Counter(), Counter()
        try:
            with (directory / "candidates.csv").open(encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    parent = row.get("parent_id")
                    if parent in assigned:
                        total[parent] += 1
                        if (row.get("status") == "duplicate"
                                and attempted_before.get(row.get("candidate_id"), rid) < round_id):
                            repeats[parent] += 1
        except OSError:
            continue
        for parent, count in total.items():
            if count >= 4 and repeats[parent] * 4 >= count * 3:
                evidence.setdefault(parent, []).append({
                    "round": round_id, "proposals": count, "repeats": repeats[parent],
                })
    retired.update({
        parent: sorted(rounds, key=lambda row: row["round"])
        for parent, rounds in evidence.items() if len(rounds) == 2
    })
    return retired


def _qed_parent_retirement(run_dir, rid, attempts, dock_limit):
    """Combine repeat-based retirement with measured follow-up effort."""
    retired = _qed_repeating_parents(run_dir, rid, attempts)
    if not dock_limit:
        return retired, {}

    counts = {}
    pending = []
    for round_id in range(rid - 1, 0, -1):
        path = run_dir / f"round_{round_id:03d}" / "docking_analysis.json"
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        followup = (report.get("selection") or {}).get("qed_plateau_followup")
        if followup is None:
            continue
        pending.append(followup)
        if "docks_since_parent_gain" in followup:
            counts.update(followup["docks_since_parent_gain"])
            break

    for followup in reversed(pending):
        selected = {
            pick["candidate_id"]: pick for pick in followup.get("selected") or []
        }
        completed = Counter()
        improved = set()
        for row in followup.get("outcomes") or []:
            pick = selected.get(row["candidate_id"])
            if pick is None or row.get("score") is None:
                continue
            parent = pick["parent_id"]
            completed[parent] += 1
            if row["score"] < pick["parent_score"]:
                improved.add(parent)
        for parent, count in completed.items():
            counts[parent] = 0 if parent in improved else counts.get(parent, 0) + count

    for parent, count in counts.items():
        if count >= dock_limit:
            retired.setdefault(parent, [{
                "round": rid, "reason": "no_measured_gain", "successful_docks": count,
            }])
    return retired, counts


def _qed_potency_fallback_history(run_dir, rid):
    for round_id in range(rid - 1, 0, -1):
        path = run_dir / f"round_{round_id:03d}" / "docking_analysis.json"
        try:
            analysis = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        followup = (analysis.get("selection") or {}).get("qed_plateau_followup") or {}
        if "potency_fallback_tried_ids" in followup:
            return set(followup["potency_fallback_tried_ids"])
    return set()


def _qed_potency_fallback(decision, parents, board, *, retired, tried):
    """Open at most one trial when the planner left no valid decision or ordinary parent."""
    if decision.get("decision") in {"test", "decline"} or parents:
        return None
    return next(
        (parent for parent in board.values()
         if parent["candidate_id"] not in retired and parent["candidate_id"] not in tried),
        None,
    )


def _qed_escape_near_hit_drought(run_dir, rid, *, rounds=5):
    if rid <= rounds:
        return False
    for round_id in range(rid - rounds, rid):
        path = run_dir / f"round_{round_id:03d}" / "docking_analysis.json"
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        incumbent = ((report.get("improvement") or {}).get("best_before_round") or {}).get("score")
        ranking = report.get("ranking") or []
        if incumbent is None or not ranking or any(row["score"] <= incumbent + 0.25 for row in ranking):
            return False
    return True


def _qed_near_hit_trial(prev_dir, rid, attempts, best, metric, fingerprint, *, retired, raw_f2=False):
    """Continue a measured trial or promote the best recent untried near-hit."""
    if prev_dir is None or best is None or (not raw_f2 and metric.weight <= 0):
        return None
    tried = set(retired)
    for round_id in range(rid - 1, max(0, rid - 7), -1):
        folder = prev_dir if round_id == rid - 1 else prev_dir.parent / f"round_{round_id:03d}"
        path = folder / "docking_analysis.json"
        if not path.is_file():
            continue
        report = json.loads(path.read_text(encoding="utf-8"))
        selection = report.get("selection") or {}
        followup = selection.get("qed_plateau_followup") or {}
        active = selection.get("raw_f2_near_hit_trial") if raw_f2 else followup.get("near_hit_trial")
        if not active:
            continue
        completed = active["completed_before_round"]
        if raw_f2:
            completed += len(set(active.get("selected_candidate_ids", [])) & {
                row["candidate_id"] for row in report.get("ranking", [])
            })
        else:
            completed += sum(
                row.get("selection_basis") == "near_hit_trial" and row.get("score") is not None
                for row in followup.get("outcomes", [])
            )
        cid = active["candidate_id"]
        if (round_id == rid - 1 and rid - active["measured_round"] <= 6 and cid not in tried
                and completed < 4 and best == active["incumbent_score"]):
            return {**active, "completed_before_round": completed}
        tried.add(cid)

    candidates = []
    for attempt in attempts:
        cid = attempt["candidate_id"]
        if (not rid - 6 <= attempt["round_id"] < rid or attempt.get("status") != "completed"
                or attempt.get("is_synthetic") or cid in tried):
            continue
        raw = (attempt.get("measurement") or {}).get("score")
        smiles = attempt.get("canonical_smiles")
        if raw is None or not smiles:
            continue
        required_qed = None if raw_f2 else 1 - (best - raw) / metric.weight
        if required_qed is not None and not 0 < required_qed < 1.0:
            continue
        qed = None if raw_f2 else metric.qed_of(smiles)
        score = raw if raw_f2 else metric.from_docking(raw, qed=qed)
        family = fingerprint.scaffold(smiles, generic=True)
        if family and best < score <= best + 0.25:
            candidates.append({
                "candidate_id": cid, "smiles": smiles, "family": family, "score": score,
                "raw_f2": raw, "qed": qed, "required_qed_at_same_raw": required_qed,
                "measured_round": attempt["round_id"], "completed_before_round": 0, "incumbent_score": best,
            })
    return min(candidates, key=lambda row: (row["score"], row["raw_f2"], row["candidate_id"]), default=None)


def _qed_plateau_parents(run_dir, rid, attempts, best, metric, fingerprint, *, retired=(), preferred=()):
    """Return up to two measured families, giving recent escape discoveries a trial."""
    if best is None:
        return [], []
    active = []
    tracked = set()
    for round_id in range(max(1, rid - 2), rid):
        path = run_dir / f"round_{round_id:03d}" / "docking_analysis.json"
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        selection = report.get("selection") or {}
        followup = selection.get("qed_plateau_followup") or {}
        tracked.update(followup.get("tracked_families") or [])
        previous = {pick["candidate_id"]: pick for pick in followup.get("selected") or []}
        escape = selection.get("escape_hop_reserve") or {}
        escaped_ids = {
            cid for name in ("candidate_ids", "other_murcko_ids", "explore_ids", "escape_fill_ids")
            for cid in escape.get(name) or []
        }
        for row in report.get("ranking") or []:
            if row["score"] > best + 0.5:
                continue
            cid = row["candidate_id"]
            pick = previous.get(cid)
            if cid not in escaped_ids and not (pick and row["score"] < pick["parent_score"]):
                continue
            smiles = row.get("smiles")
            family = fingerprint.scaffold(smiles, generic=True) if smiles else None
            if cid in escaped_ids and family in tracked:
                continue
            if family:
                tracked.add(family)
                active.append({
                    "candidate_id": cid, "smiles": row["smiles"], "score": row["score"],
                    "family": family, "trial_round": round_id,
                })

    fallback = []
    for attempt in attempts:
        if (attempt["round_id"] >= rid or attempt.get("status") != "completed"
                or attempt.get("is_synthetic")):
            continue
        raw = (attempt.get("measurement") or {}).get("score")
        smiles = attempt.get("canonical_smiles")
        if raw is None or raw > best + 0.5 or not smiles:
            continue
        score = metric.from_docking(raw, smiles=smiles)
        if score <= best + 0.5:
            family = fingerprint.scaffold(smiles, generic=True)
            if family and (family not in tracked or score <= best):
                fallback.append({
                    "candidate_id": attempt["candidate_id"], "smiles": smiles, "score": score,
                    "family": family, "trial_round": None,
                })
    parents = []
    families = set()
    parent_ids = set(retired)
    ordered = sorted(active, key=lambda row: (row["score"], -row["trial_round"]))
    ordered.extend(preferred)
    ordered.extend(sorted(fallback, key=lambda row: row["score"]))
    for parent in ordered:
        family = fingerprint.scaffold(parent["smiles"], generic=True)
        if family and parent["candidate_id"] not in parent_ids and family not in families:
            parents.append({**parent, "family": family})
            families.add(family)
            parent_ids.add(parent["candidate_id"])
            if len(parents) == 2:
                break
    return parents, sorted(tracked)


def _recent_qed_siblings(run_dir, rid, parents):
    siblings = {parent["candidate_id"]: [parent["smiles"]] for parent in parents}
    if not siblings:
        return siblings
    for round_id in range(max(1, rid - 8), rid):
        path = run_dir / f"round_{round_id:03d}" / "docking_analysis.json"
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for row in report.get("ranking") or []:
            if row.get("parent_id") in siblings:
                siblings[row["parent_id"]].append(row["smiles"])
    return siblings


def _pick_qed_plateau_followup(pool, parents, batch, *, limit, weight, eligible, fingerprint, history,
                              remaining_docks=None, use_predicted_f=True):
    from docking_selection.fingerprints import max_similarity, rank_normalize

    picks = []
    selected = set()
    for index, parent in enumerate(parents):
        parent_id = parent["candidate_id"]
        slots = min(3 - index, limit - len(picks))
        if remaining_docks is not None:
            slots = min(slots, remaining_docks[parent_id])
        if slots <= 0:
            continue
        siblings = []
        for row in pool:
            if (row.get("proposal") or {}).get("parent_id") != parent_id:
                continue
            score = _row_rank_score(row, use_predicted_f=use_predicted_f, weight=weight)
            if score is not None and row["candidate_id"] not in selected:
                siblings.append((score, row["candidate_id"], row["canonical_smiles"]))
        siblings.sort()
        anchors = list(history[parent_id])

        def admit(candidate, basis, novelty=None):
            score, cid, smiles = candidate
            if not eligible(smiles):
                return False
            admitted = batch.admit("qed_followup", [{
                "candidate_id": cid, "reason": f"qed_plateau_followup | {basis} | parent={parent_id}",
                "parent_id": parent_id, "parent_score": parent["score"], "family": parent["family"],
                "selection_basis": basis, "predicted_score": score, "novelty": novelty,
            }], scaffold_cap=max(batch.cap, 3) if use_predicted_f else batch.cap)
            if not admitted:
                return False
            picks.extend(admitted)
            selected.add(cid)
            anchors.append(smiles)
            return True

        # Keep a predicted winner in each family before giving novelty a seat.
        n_ranked = max(1, slots - 1)
        for candidate in siblings:
            if admit(candidate, "predicted_objective"):
                n_ranked -= 1
                slots -= 1
                if not n_ranked:
                    break
        if slots and anchors and siblings:
            remaining = [
                item for item in siblings
                if item[1] not in selected and item[0] <= siblings[0][0] + 2.0
            ]
            anchor_fps = [fingerprint.fingerprint(smiles) for smiles in dict.fromkeys(anchors)]
            novelty = [
                1.0 - max_similarity(fingerprint.fingerprint(smiles), anchor_fps)
                for _, _, smiles in remaining
            ]
            potency_ranks = rank_normalize([-item[0] for item in remaining])
            novelty_ranks = rank_normalize(novelty)
            probes = sorted(
                zip(remaining, novelty, potency_ranks, novelty_ranks),
                key=lambda item: (-(0.4 * item[2] + 0.6 * item[3]), item[0]),
            )
            for candidate, distance, _, _ in probes:
                if admit(candidate, "novelty_probe", distance):
                    slots -= 1
                    break
        if slots:
            for candidate in siblings:
                if candidate[1] not in selected and admit(candidate, "predicted_objective"):
                    slots -= 1
                    if not slots:
                        break
    return picks


def _underlimit_measured_parents(attempts):
    measured = {}
    for attempt in attempts:
        measurement = attempt.get("measurement") or {}
        score = measurement.get("score")
        if (attempt.get("status") == "completed" and not attempt.get("is_synthetic")
                and measurement.get("direction") == "minimize" and isinstance(score, (int, float))):
            measured[attempt["candidate_id"]] = (score, attempt["round_id"])
    return measured


def _underlimit_followup(run_dir, round_id, measured, pool, batch, force_starters, limit, *, max_picks=2):
    """Reserve at most one direct child for each of two measured parents."""

    for source_round in range(round_id - 1, max(0, round_id - 3), -1):
        path = run_dir / f"round_{source_round:03d}" / "docking_analysis.json"
        try:
            improvement = json.loads(path.read_text(encoding="utf-8")).get("improvement") or {}
        except (OSError, json.JSONDecodeError):
            continue
        candidate = (improvement.get("best_this_round") or {}).get("candidate_id")
        if (improvement.get("improved") and candidate in measured
                and measured[candidate][1] == source_round):
            break
    else:
        return None, []

    force_starters[:] = batch.admit("seed", force_starters)
    slots = min(max_picks, limit - len(force_starters))
    if not slots:
        return source_round, []
    incumbent = min(score for score, _ in measured.values())
    options = {"improving_parent": [], "alternate_parent": []}
    for row in pool:
        parent_ids = _proposal_parent_ids(row.get("proposal"))
        score = _row_rank_score(row, use_predicted_f=False, weight=10.0)
        if score is None:
            continue
        is_grow = _enum_grow_me_hypothesis(row)
        if candidate in parent_ids:
            options["improving_parent"].append((measured[candidate][0], not is_grow, score, row["candidate_id"], candidate))
        else:
            for parent in parent_ids & measured.keys():
                parent_score, _ = measured[parent]
                if parent_score <= incumbent + 0.5:
                    options["alternate_parent"].append((parent_score, not is_grow, score, row["candidate_id"], parent))
    selected = []
    for purpose, ranked in options.items():
        if len(selected) >= slots:
            break
        for parent_score, _, predicted, cid, parent in sorted(ranked):
            pick = {
                "candidate_id": cid, "reason": f"underlimit_followup_{purpose} | parent={parent}",
                "parent_id": parent, "parent_score": parent_score, "predicted_score": predicted,
            }
            admitted = batch.admit("underlimit_followup", [pick])
            if admitted:
                selected.extend(admitted)
                break
    return source_round, selected


def _enum_edit_type(proposal):
    proposal = proposal or {}
    prefix, _, _ = str(proposal.get("hypothesis") or "").partition("|")
    if prefix == "enum_edits" and proposal.get("generation_source", "enum_edits") == "enum_edits":
        return next((field[5:] for field in proposal["hypothesis"].split("|") if field.startswith("edit=")), None)
    return None


def _underlimit_tested_edits(store, attempts):
    completed_by_round = {}
    for attempt in attempts:
        if attempt["status"] == "completed":
            completed_by_round.setdefault(attempt["round_id"], set()).add(attempt["candidate_id"])
    tested = set()
    for round_id, completed in completed_by_round.items():
        for row in store.payload(round_id, "screening", []) or []:
            if row["candidate_id"] not in completed:
                continue
            proposal = row.get("proposal")
            edit = _enum_edit_type(proposal)
            if edit:
                tested.update((parent, edit) for parent in _proposal_parent_ids(proposal))
    return tested


def _underlimit_enum_block(rsi):
    return rsi >= 5 and (rsi - 5) % 5 < 3


def _pick_underlimit_plateau_enum(scored, batch, *, measured, tested, available, max_picks=2):
    """Reserve distinct edits from at most two competitive measured parents."""
    if not measured or min(available, max_picks) < 1:
        return []
    incumbent = min(score for score, _ in measured.values())
    ranked = []
    for row in scored:
        proposal = row.get("proposal") or {}
        edit = _enum_edit_type(proposal)
        if not edit:
            continue
        score = _row_rank_score(row, use_predicted_f=False, weight=10.0)
        if score is None:
            continue
        for parent in _proposal_parent_ids(proposal) & measured.keys():
            parent_score = measured[parent][0]
            if parent_score <= incumbent + 0.5:
                ranked.append((parent_score, (parent, edit) in tested, score, row["candidate_id"], parent, edit))
    def fits(options):
        keys = Counter(batch.keys[item[3]] for item in options if batch.keys[item[3]])
        return all(batch.counts[key] + count <= batch.cap for key, count in keys.items())

    ranked = [item for item in sorted(ranked) if fits((item,))]
    if not ranked:
        return []
    chosen = (ranked[0],)
    if min(available, max_picks) >= 2:
        chosen = next(
            (
                (first, second)
                for index, first in enumerate(ranked)
                for second in ranked[index + 1:]
                if all(first[key] != second[key] for key in (3, 4, 5)) and fits((first, second))
            ),
            chosen,
        )
    picks = [
        {
            "candidate_id": candidate_id,
            "reason": f"underlimit_plateau_enum | edit={edit} | parent={parent}",
            "parent_id": parent, "parent_score": parent_score,
            "edit_type": edit, "previously_tested_on_parent": seen, "predicted_score": score,
        }
        for parent_score, seen, score, candidate_id, parent, edit in chosen
    ]
    return batch.admit("underlimit_plateau_enum", picks)


def _designer_nomination_pair(pool, attempts, batch, selector, *, parent_cutoff=None):
    """Find a designer/forecast disagreement among children of the same measured parent."""
    measured = {
        attempt["candidate_id"]: attempt["measurement"]["score"]
        for attempt in attempts
        if attempt["status"] == "completed" and not attempt.get("is_synthetic")
        and (attempt.get("measurement") or {}).get("direction") == "minimize"
        and (parent_cutoff is None or attempt["measurement"]["score"] <= parent_cutoff)
    }
    siblings = {}
    for row in pool:
        proposal = row.get("proposal") or {}
        parent = proposal.get("parent_id")
        if proposal.get("generation_source") != "designer" or parent not in measured:
            continue
        score = _row_rank_score(row, use_predicted_f=False, weight=10.0)
        if score is None:
            continue
        siblings.setdefault(parent, []).append((score, row["candidate_id"], row))

    for parent in sorted(siblings, key=lambda cid: (measured[cid], cid)):
        rows = sorted(siblings[parent], key=lambda item: item[:2])
        if len(rows) < 2 or not any(item[2]["proposal"].get("designer_nominee") for item in rows):
            continue
        eligible = []
        for item in rows:
            smiles = item[2]["canonical_smiles"]
            if selector.config.exclude_reference_members and selector.reference is not None and smiles in selector.reference:
                continue
            if selector.dockability is not None and not selector.dockability.check(smiles).ok:
                continue
            eligible.append(item)
        if not eligible:
            continue
        predicted, chemprop, _ = eligible[0]
        if eligible[0][2]["proposal"].get("designer_nominee"):
            continue
        for nominee_predicted, nominee, row in eligible[1:]:
            if not row["proposal"].get("designer_nominee"):
                continue
            required = Counter(batch.keys[cid] for cid in (nominee, chemprop) if batch.keys[cid])
            if any(batch.counts[key] + count > batch.cap for key, count in required.items()):
                continue
            picks = batch.admit("designer_nomination_pair", [
                {"candidate_id": nominee, "reason": "designer_nomination_pair | designer"},
                {"candidate_id": chemprop, "reason": "designer_nomination_pair | chemprop"},
            ])
            return picks, {
                "parent_id": parent, "parent_score": measured[parent],
                "designer": {"candidate_id": nominee, "predicted": nominee_predicted},
                "chemprop": {"candidate_id": chemprop, "predicted": predicted},
            }
    return [], None


def _pick_champion_parent_docks(
    scored: list,
    n: int,
    *,
    champion_smiles: str | None,
    use_predicted_f: bool = False,
    weight: float = 10.0,
) -> list[dict]:
    """Reserve novel kids of the live archive champion (LLM local + tools).

    Peak LLM seats often re-propose already-docked F/Cl/CF3 analogs (duplicates).
    When a novel champion child is scored, force a docking slot so portfolio
    diversity cannot skip the only live peak SAR of the round.
    """
    if n < 1 or not isinstance(champion_smiles, str) or not champion_smiles.strip():
        return []
    champ = champion_smiles.strip()
    champ_id = molecule_id(champ)
    pool = []
    for row in scored:
        if not isinstance(row, dict):
            continue
        cid = row.get("candidate_id")
        if not isinstance(cid, str) or not cid:
            continue
        # Skip exact champion copy.
        if row.get("canonical_smiles") == champ or cid == champ_id:
            continue
        proposal = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
        parent_id = proposal.get("parent_id")
        parent_ids = proposal.get("parent_ids") if isinstance(proposal.get("parent_ids"), list) else []
        hyp = proposal.get("hypothesis") if isinstance(proposal, dict) else None
        hyp_parent = _hypothesis_parent_smiles(hyp)
        is_child = (
            parent_id == champ_id
            or champ_id in parent_ids
            or hyp_parent == champ
        )
        if not is_child:
            continue
        score = _row_rank_score(row, use_predicted_f=use_predicted_f, weight=weight)
        if score is None:
            continue
        pool.append((score, cid))
    pool.sort(key=lambda t: (t[0], t[1]))
    label = "predicted_f" if use_predicted_f else "predicted"
    out = []
    for score, cid in pool[:n]:
        out.append({
            "candidate_id": cid,
            "reason": (
                f"champion_parent_reserve | {label}={score:.3f} "
                f"| parent=archive_champion"
            ),
        })
    return out


def _load_focus_parent_targets(
    run_dir: Path,
    round_id: int,
) -> tuple[list[str], list[str]]:
    """Return (focus_parent_smiles, focus_seed_ids) for this round's soft picks."""
    smiles: list[str] = []
    seed_ids: list[str] = []
    sd_path = run_dir / f"round_{int(round_id):03d}" / "strategy_decision.json"
    if sd_path.is_file():
        try:
            sd = json.loads(sd_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            sd = None
        if isinstance(sd, dict):
            for s in sd.get("focus_parents") or []:
                if isinstance(s, str) and s.strip() and s.strip() not in smiles:
                    smiles.append(s.strip())
    # Seed ids from the open allocation journal (board_* parents need these).
    try:
        from experiment_memory.allocation_journal import load_journal

        for row in load_journal(run_dir):
            if row.get("status") != "open":
                continue
            if row.get("opened_round") != int(round_id):
                continue
            for s in row.get("focus_parents") or []:
                if isinstance(s, str) and s.strip() and s.strip() not in smiles:
                    smiles.append(s.strip())
            for sid in row.get("focus_seed_ids") or []:
                if isinstance(sid, str) and sid and sid not in seed_ids:
                    seed_ids.append(sid)
            for entry in row.get("focus_entries") or []:
                if not isinstance(entry, dict):
                    continue
                sid = entry.get("seed_id")
                smi = entry.get("smiles")
                if isinstance(sid, str) and sid and sid not in seed_ids:
                    seed_ids.append(sid)
                if isinstance(smi, str) and smi.strip() and smi.strip() not in smiles:
                    smiles.append(smi.strip())
            break
    except Exception:
        pass
    # Always include canonical mol_ ids for SMILES parents.
    for smi in smiles:
        mid = molecule_id(smi)
        if mid not in seed_ids:
            seed_ids.append(mid)
    return smiles, seed_ids


def _pick_focus_parent_docks(
    scored: list,
    n: int,
    *,
    focus_parents: list[str] | None,
    focus_seed_ids: list[str] | None = None,
    use_predicted_f: bool = False,
    weight: float = 10.0,
    one_per_parent: bool = False,
) -> list[dict]:
    """Reserve kids of soft-LLM focus parents ranked by predicted f or ChemProp.

    Spreads slots across parents (best child each), then fills remaining by
    score so one fortress lineage cannot consume the whole reserve.
    """
    if n < 1:
        return []
    parents = [s.strip() for s in (focus_parents or []) if isinstance(s, str) and s.strip()]
    seeds = [s for s in (focus_seed_ids or []) if isinstance(s, str) and s]
    if not parents and not seeds:
        return []

    id_to_label: dict[str, str] = {}
    parent_smiles = set(parents)
    parent_exact_ids = {molecule_id(s) for s in parents} | set(seeds)
    for i, smi in enumerate(parents):
        id_to_label[smi] = smi
        id_to_label[molecule_id(smi)] = smi
        if i < len(seeds):
            id_to_label[seeds[i]] = smi
    for sid in seeds:
        id_to_label.setdefault(sid, sid)

    by_parent: dict[str, list[tuple[float, str]]] = {}
    all_kids: list[tuple[float, str, str]] = []

    for row in scored:
        if not isinstance(row, dict):
            continue
        cid = row.get("candidate_id")
        if not isinstance(cid, str) or not cid:
            continue
        smi = row.get("canonical_smiles")
        # Skip exact parent copies.
        if isinstance(smi, str) and smi in parent_smiles:
            continue
        if cid in parent_exact_ids:
            continue
        proposal = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
        parent_id = proposal.get("parent_id")
        parent_ids_list = (
            proposal.get("parent_ids")
            if isinstance(proposal.get("parent_ids"), list)
            else []
        )
        hyp = proposal.get("hypothesis") if isinstance(proposal, dict) else None
        hyp_parent = _hypothesis_parent_smiles(hyp)
        matched_label: str | None = None
        if isinstance(parent_id, str) and parent_id in id_to_label:
            matched_label = id_to_label[parent_id]
        else:
            for pid in parent_ids_list:
                if isinstance(pid, str) and pid in id_to_label:
                    matched_label = id_to_label[pid]
                    break
        if (
            matched_label is None
            and isinstance(hyp_parent, str)
            and hyp_parent in id_to_label
        ):
            matched_label = id_to_label[hyp_parent]
        if matched_label is None:
            continue
        score = _row_rank_score(row, use_predicted_f=use_predicted_f, weight=weight)
        if score is None:
            continue
        by_parent.setdefault(matched_label, []).append((score, cid))
        all_kids.append((score, cid, matched_label))

    for bucket in by_parent.values():
        bucket.sort(key=lambda t: (t[0], t[1]))
    all_kids.sort(key=lambda t: (t[0], t[1]))

    picked: list[dict] = []
    seen: set[str] = set()
    label = "predicted_f" if use_predicted_f else "predicted"

    def _take(score: float, cid: str, parent_key: str) -> None:
        if cid in seen or len(picked) >= n:
            return
        seen.add(cid)
        picked.append(
            {
                "candidate_id": cid,
                "reason": (
                    f"focus_parent_reserve | {label}={score:.3f} "
                    f"| parent={parent_key[:48]}"
                ),
            }
        )

    # Pass 1: best child per focus parent (fair coverage).
    order = list(parents) + [k for k in by_parent if k not in parent_smiles]
    for key in order:
        kids = by_parent.get(key) or []
        if kids:
            score, cid = kids[0]
            _take(score, cid, key)
    if one_per_parent:
        return picked
    # Pass 2: fill remaining by global rank among focus children.
    for score, cid, key in all_kids:
        if len(picked) >= n:
            break
        _take(score, cid, key)
    return picked


# Generative hop tools that must get docking slots under MCTS escape/reseed.
_ESCAPE_HOP_DOCK_TOOLS = frozenset(
    {
        "graphga_escape",
        "scaffold_hop_retrieve",
        "rxn_explore",
        "selfies_mutate",
        "pick_dockstring_seeds",
    }
)
_ESCAPE_NO_BOOST_TOOLS = frozenset({"brics_crossover", "brics_replace"})


def _hypothesis_tool_name(hypothesis: str | None) -> str | None:
    if not isinstance(hypothesis, str) or not hypothesis:
        return None
    head = hypothesis.split("|", 1)[0].strip()
    return head or None


def _escape_hop_hypothesis(row: dict) -> bool:
    """True when scored candidate came from a generative hop tool."""
    proposal = row.get("proposal") if isinstance(row, dict) else None
    hyp = proposal.get("hypothesis") if isinstance(proposal, dict) else None
    src = _hypothesis_tool_name(hyp)
    if src in _ESCAPE_HOP_DOCK_TOOLS:
        return True
    if isinstance(hyp, str) and hyp.startswith("tool_carryover|"):
        for part in hyp.split("|"):
            if part.startswith("from="):
                return part.split("=", 1)[1].strip() in _ESCAPE_HOP_DOCK_TOOLS
    return False


def _row_rank_score(
    row: dict,
    *,
    use_predicted_f: bool,
    weight: float = 10.0,
) -> float | None:
    """Minimize: predicted f when QED-pen, else raw ChemProp dock."""
    if use_predicted_f:
        return _predicted_f(row, weight=weight)
    pred = row.get("prediction") if isinstance(row.get("prediction"), dict) else {}
    try:
        return float(pred.get("score"))
    except (TypeError, ValueError):
        return None


def _pick_escape_hop_docks(
    scored: list,
    n: int,
    *,
    use_predicted_f: bool = False,
    weight: float = 10.0,
    run_best_f: float | None = None,
    max_delta_f: float | None = None,
) -> list[dict]:
    """Reserve hop-tool kids ranked by predicted f (QED-pen) or raw ChemProp.

    Optional ``max_delta_f`` drops hops whose predicted f is farther than
    run_best + margin — stops filling the budget with +2 kcal escapes.
    """
    if n < 1:
        return []
    ceiling = None
    if (
        use_predicted_f
        and run_best_f is not None
        and max_delta_f is not None
    ):
        try:
            ceiling = float(run_best_f) + float(max_delta_f)
        except (TypeError, ValueError):
            ceiling = None
    pool = []
    for row in scored:
        if not isinstance(row, dict) or not _escape_hop_hypothesis(row):
            continue
        cid = row.get("candidate_id")
        if not isinstance(cid, str) or not cid:
            continue
        score = _row_rank_score(row, use_predicted_f=use_predicted_f, weight=weight)
        if score is None:
            continue
        if ceiling is not None and score > ceiling:
            continue
        pool.append((score, cid))
    pool.sort(key=lambda t: (t[0], t[1]))
    label = "predicted_f" if use_predicted_f else "predicted"
    out = []
    for score, cid in pool[:n]:
        out.append(
            {
                "candidate_id": cid,
                "reason": (
                    f"escape_hop_reserve | {label}={score:.3f} "
                    f"(ranked among scaffold_hop/rxn/selfies/dockstring)"
                ),
            }
        )
    return out


def _pick_explore_mode_docks(
    scored: list,
    n: int,
    *,
    use_predicted_f: bool = False,
    weight: float = 10.0,
    run_best_f: float | None = None,
    max_delta_f: float | None = None,
) -> list[dict]:
    """Reserve explore-mode kids ranked by predicted f when QED-pen."""
    if n < 1:
        return []
    ceiling = None
    if (
        use_predicted_f
        and run_best_f is not None
        and max_delta_f is not None
    ):
        try:
            ceiling = float(run_best_f) + float(max_delta_f)
        except (TypeError, ValueError):
            ceiling = None
    pool = []
    for row in scored:
        if not isinstance(row, dict):
            continue
        proposal = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
        mode = proposal.get("mode") or row.get("mode")
        if mode != "explore":
            continue
        cid = row.get("candidate_id")
        if not isinstance(cid, str) or not cid:
            continue
        score = _row_rank_score(row, use_predicted_f=use_predicted_f, weight=weight)
        if score is None:
            continue
        if ceiling is not None and score > ceiling:
            continue
        pool.append((score, cid))
    pool.sort(key=lambda t: (t[0], t[1]))
    label = "predicted_f" if use_predicted_f else "predicted"
    out = []
    for score, cid in pool[:n]:
        out.append(
            {
                "candidate_id": cid,
                "reason": (
                    f"explore_mode_reserve | {label}={score:.3f} "
                    f"(ranked explore-mode on diversify plateau)"
                ),
            }
        )
    return out


def _pick_champion_family_f_docks(
    scored: list,
    n: int,
    *,
    champion_smiles: str | None,
    run_best_f: float | None,
    margin: float = 1.25,
    weight: float = 10.0,
    min_parent_similarity: float = 0.55,
) -> list[dict]:
    """Reserve near-champ SAR with competitive predicted f (before distant hops)."""
    if n < 1 or not champion_smiles or run_best_f is None:
        return []
    try:
        ceiling = float(run_best_f) + float(margin)
    except (TypeError, ValueError):
        return []
    parent_smis = [champion_smiles]
    pool: list[tuple[float, str]] = []
    for row in scored:
        if not isinstance(row, dict):
            continue
        cid = row.get("candidate_id")
        if not isinstance(cid, str) or not cid:
            continue
        pred_f = _predicted_f(row, weight=weight)
        if pred_f is None or pred_f > ceiling:
            continue
        proposal = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
        child = row.get("canonical_smiles") or proposal.get("smiles")
        # Prefer kids of champ or high-sim to champ.
        parents = _proposal_parent_smiles(proposal, {})
        hyp_parent = _hypothesis_parent_smiles(
            proposal.get("hypothesis") if isinstance(proposal, dict) else None
        )
        if isinstance(hyp_parent, str):
            parents = list(parents) + [hyp_parent]
        is_child = champion_smiles in parents or any(
            molecule_id(champion_smiles) == p for p in parents if isinstance(p, str)
        )
        sim = _parent_similarity(
            child if isinstance(child, str) else None, parent_smis
        )
        if not is_child and (sim is None or sim < float(min_parent_similarity)):
            continue
        pool.append((float(pred_f), cid))
    pool.sort(key=lambda t: (t[0], t[1]))
    out = []
    for pred_f, cid in pool[:n]:
        out.append(
            {
                "candidate_id": cid,
                "reason": (
                    f"champion_family_f_reserve | predicted_f={pred_f:.3f} "
                    f"(within {margin:.2f} of run_best_f={float(run_best_f):.3f})"
                ),
            }
        )
    return out


def _row_smiles(row: dict | None) -> str | None:
    if not isinstance(row, dict):
        return None
    smi = row.get("canonical_smiles")
    if isinstance(smi, str) and smi.strip():
        return smi.strip()
    proposal = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
    smi = proposal.get("smiles")
    return smi.strip() if isinstance(smi, str) and smi.strip() else None


def _murcko_of_smiles(smiles: str | None) -> str | None:
    if not isinstance(smiles, str) or not smiles.strip():
        return None
    try:
        from rdkit import Chem
        from rdkit.Chem.Scaffolds import MurckoScaffold

        mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            return None
        return MurckoScaffold.MurckoScaffoldSmiles(mol=mol)
    except Exception:
        return None


def _pick_other_murcko_f_docks(
    scored: list,
    n: int,
    *,
    ban_murckos: set[str] | None,
    run_best_f: float | None,
    margin: float = 2.25,
    weight: float = 10.0,
    use_predicted_f: bool = True,
) -> list[dict]:
    """Reserve competitive kids on scaffolds other than the champ Murcko.

    Ranking uses predicted f (QED-pen) or raw ChemProp dock when
    ``use_predicted_f`` is false.
    """
    if n < 1 or run_best_f is None:
        return []
    try:
        ceiling = float(run_best_f) + float(margin)
    except (TypeError, ValueError):
        return []
    banned = {m for m in (ban_murckos or set()) if isinstance(m, str) and m}
    label = "predicted_f" if use_predicted_f else "predicted"
    pool: list[tuple[float, str]] = []
    for row in scored:
        if not isinstance(row, dict):
            continue
        cid = row.get("candidate_id")
        if not isinstance(cid, str) or not cid:
            continue
        smi = _row_smiles(row)
        murcko = _murcko_of_smiles(smi)
        if murcko is None or murcko in banned:
            continue
        score = _row_rank_score(
            row, use_predicted_f=use_predicted_f, weight=weight
        )
        if score is None or score > ceiling:
            continue
        pool.append((float(score), cid))
    pool.sort(key=lambda t: (t[0], t[1]))
    out: list[dict] = []
    for score, cid in pool[:n]:
        out.append(
            {
                "candidate_id": cid,
                "reason": (
                    f"other_murcko_f_reserve | {label}={score:.3f} "
                    f"(within {margin:.2f} of run_best={float(run_best_f):.3f}; "
                    f"not champ Murcko)"
                ),
            }
        )
    return out


def _pick_qed_scout_docks(scored, *, n, weight, incumbent_scaffold):
    """Rank fresh, high-QED scaffold reps by the predicted campaign objective."""
    best_by_scaffold = {}
    for row in scored:
        smiles = _row_smiles(row)
        scaffold = _murcko_of_smiles(smiles)
        if not scaffold or scaffold == incumbent_scaffold:
            continue
        qed = _qed_of_smiles(smiles)
        if qed is None or qed < 0.80:
            continue
        score = _predicted_f(row, weight=weight)
        if score is None:
            continue
        candidate = (score, row["candidate_id"], qed)
        if scaffold not in best_by_scaffold or candidate < best_by_scaffold[scaffold]:
            best_by_scaffold[scaffold] = candidate
    return [
        {"candidate_id": cid, "reason": f"qed_scout_reserve | predicted_f={score:.3f} | QED={qed:.3f}"}
        for score, cid, qed in sorted(best_by_scaffold.values())[:n]
    ]


def _effective_escape_dock_caps(
    settings: dict,
    config: RoundConfig,
    *,
    escape_active: bool,
    escape_reason: str | None = None,
) -> tuple[int, int]:
    """Return (docking_budget, batch_size), raised when escape is active."""
    budget = int(config.docking_budget)
    batch = int(config.docking_batch_size)
    if not escape_active or (
        escape_reason == "phase_a" and (settings.get("escape_docking_min_rsi") or 0) > 0
    ):
        return budget, batch
    raw_budget = settings.get("escape_docking_budget")
    raw_batch = settings.get("escape_docking_batch_size")
    if raw_budget is not None:
        try:
            budget = max(budget, int(raw_budget))
        except (TypeError, ValueError):
            pass
    if raw_batch is not None:
        try:
            batch = max(batch, int(raw_batch))
        except (TypeError, ValueError):
            pass
    elif raw_budget is not None:
        batch = max(batch, budget)
    if budget > 0:
        batch = min(batch, budget)
    return budget, batch


def _peek_escape_decision(
    *,
    run_dir: Path,
    settings: dict,
    prev_dir: Path | None,
    best_score: float | None,
    rounds_since_improvement: int,
):
    """Resolve escape-budget state before selection/planning dock caps."""
    from strategy_planner.campaign_inbox import (
        inbox_force_escape_rounds,
        load_campaign_inbox,
    )
    from strategy_planner.escape_budget import (
        count_lineages_le,
        load_force_rounds,
        resolve_escape_budget,
    )

    soft_thr = None
    try:
        soft_thr = float(settings.get("soft_threshold"))
    except (TypeError, ValueError):
        soft_thr = None
    lineage_thr = soft_thr if soft_thr is not None else -12.5
    elites_for_lineage: list[dict] = []
    if prev_dir is not None:
        elites_path = prev_dir / "elites.json"
        if elites_path.is_file():
            try:
                elites_payload = json.loads(elites_path.read_text(encoding="utf-8"))
                members = elites_payload.get("members") or []
                if isinstance(members, list):
                    elites_for_lineage = [m for m in members if isinstance(m, dict)]
            except (OSError, json.JSONDecodeError, TypeError):
                elites_for_lineage = []
    n_lineages = count_lineages_le(elites_for_lineage, threshold=lineage_thr)
    inbox = load_campaign_inbox(run_dir)
    return resolve_escape_budget(
        settings,
        best_score=best_score,
        soft_threshold=soft_thr,
        n_lineages_le_soft=n_lineages,
        rounds_since_improvement=rounds_since_improvement,
        force_rounds=load_force_rounds(run_dir),
        inbox_force_rounds=inbox_force_escape_rounds(inbox),
    )


def _enforce_same_murcko_cap(
    reserved: list[dict],
    *,
    scored_by_id: dict[str, dict],
    champ_murcko: str | None,
    cap: int,
) -> list[dict]:
    """Drop excess same-Murcko local reserves (keeps earlier / higher-priority rows)."""
    if not champ_murcko or cap < 1 or not reserved:
        return reserved
    kept: list[dict] = []
    n_same = 0
    for row in reserved:
        cid = row.get("candidate_id") if isinstance(row, dict) else None
        src = scored_by_id.get(cid) if isinstance(cid, str) else None
        murcko = _murcko_of_smiles(_row_smiles(src))
        if murcko == champ_murcko:
            if n_same >= cap:
                continue
            n_same += 1
        kept.append(row)
    return kept


def _count_near_miss_f(
    scored: list,
    *,
    run_best_f: float | None,
    margin: float,
    weight: float = 10.0,
    require_murcko: str | None = None,
) -> int:
    """How many scored kids have predicted f within ``margin`` of run-best."""
    if run_best_f is None:
        return 0
    try:
        ceiling = float(run_best_f) + float(margin)
    except (TypeError, ValueError):
        return 0
    n = 0
    for row in scored:
        if not isinstance(row, dict):
            continue
        if require_murcko:
            if _murcko_of_smiles(_row_smiles(row)) != require_murcko:
                continue
        pred_f = _predicted_f(row, weight=weight)
        if pred_f is None or pred_f > ceiling:
            continue
        n += 1
    return n


def _resolve_f2_plateau_dock_mix(
    settings: dict,
    *,
    rsi: int | None,
    n_near_miss_tight: int,
    force_hop_docks: bool,
    diversify_escape: bool,
    measured_near_best_gain: bool = False,
) -> dict:
    """Adaptive local vs escape seat mix for f2_qed_pen plateaus.

    Modes
    -----
    polish:
        Recent new best (RSI < polish window) → full local, no escape floor.
    deepen:
        Bounded window only: productive near-misses *and* RSI still below
        ``plateau_deepen_max_rsi``. QED-pen requires a recent measured gain
        after a two-round trial.
    escape:
        Sterile after polish, **or** deepen window expired (high RSI) → leave
        the champion Murcko. High-RSI escape uses a stronger floor/cap.
    normal:
        No plateau pressure.
    """
    def _cfg_int(key: str, default: int) -> int:
        try:
            return int(settings.get(key, default) or default)
        except (TypeError, ValueError):
            return int(default)

    rsi_i = max(0, int(rsi or 0))
    # Raw F2 underlimit: short polish window so far-from-soft plateaus escape sooner.
    default_polish = (
        6 if str(settings.get("display_score") or "") == "f2_qed_pen" else 2
    )
    polish_r = max(0, _cfg_int("qed_polish_rounds", default_polish))
    # Deepen is temporary. After this RSI, pivot even if near-misses look hot.
    default_deepen = (
        max(12, _cfg_int("champion_stall_escape_rsi", 8))
        if str(settings.get("display_score") or "") == "f2_qed_pen"
        else max(4, _cfg_int("champion_stall_escape_rsi", 8))
    )
    deepen_max = max(
        polish_r + 1,
        _cfg_int("plateau_deepen_max_rsi", default_deepen),
    )
    productive_min = max(1, _cfg_int("near_miss_productive_min", 2))
    productive = int(n_near_miss_tight) >= productive_min
    if str(settings.get("display_score") or "") == "f2_qed_pen" and rsi_i >= polish_r + 2:
        productive = productive and measured_near_best_gain
    plateau_pressure = bool(force_hop_docks or diversify_escape)
    deepen_expired = rsi_i >= deepen_max

    base_focus = max(0, _cfg_int("focus_parent_dock_slots", 0))
    base_near = max(0, _cfg_int("near_miss_f_dock_slots", 0))
    base_family = max(0, _cfg_int("champion_family_f_dock_slots", 4))
    base_champ = max(0, _cfg_int("champion_lineage_dock_slots", 4))
    base_hop = max(0, _cfg_int("escape_hop_dock_slots", 4))
    base_other = max(0, _cfg_int("other_murcko_f_dock_slots", 5))
    base_escape_floor = max(0, _cfg_int("escape_floor_dock_slots", 5))

    if not plateau_pressure:
        mode = "normal"
    elif rsi_i < polish_r:
        mode = "polish"
    elif deepen_expired:
        # Local optimum: stop re-trying the same deepen strategy.
        mode = "escape"
    elif productive:
        mode = "deepen"
    else:
        mode = "escape"

    if mode == "normal":
        return {
            "mode": mode,
            "plateau_escape": False,
            "escape_floor": 0,
            "n_focus": base_focus,
            "n_near": base_near,
            "n_family": base_family,
            "n_champ": base_champ,
            "n_hop": base_hop if force_hop_docks else 0,
            "n_other": 0,
            "same_murcko_cap": 0,
            "ban_champ_murcko": False,
            "n_near_miss_tight": int(n_near_miss_tight),
            "productive": productive,
            "escape_timed_out": deepen_expired,
            "rsi": rsi_i,
        }

    if mode == "polish":
        return {
            "mode": mode,
            "plateau_escape": False,
            "escape_floor": 0,
            "n_focus": base_focus,
            "n_near": base_near,
            "n_family": base_family,
            "n_champ": base_champ,
            "n_hop": 0,
            "n_other": 0,
            "same_murcko_cap": 0,
            "ban_champ_murcko": False,
            "n_near_miss_tight": int(n_near_miss_tight),
            "productive": productive,
            "escape_timed_out": False,
            "rsi": rsi_i,
        }

    if mode == "deepen":
        # Bounded local restore with a small escape probe.
        deepen_floor = max(0, _cfg_int("deepen_escape_floor_dock_slots", 2))
        return {
            "mode": mode,
            "plateau_escape": True,
            "escape_floor": deepen_floor,
            "n_focus": max(
                base_focus, _cfg_int("deepen_focus_dock_slots", max(base_focus, 5))
            ),
            "n_near": max(
                base_near, _cfg_int("deepen_near_miss_dock_slots", max(base_near, 4))
            ),
            "n_family": max(
                base_family,
                _cfg_int("deepen_family_f_dock_slots", max(base_family, 4)),
            ),
            "n_champ": max(
                base_champ,
                _cfg_int("deepen_champion_lineage_dock_slots", max(base_champ, 2)),
            ),
            "n_hop": min(base_hop, 2 if productive else 1),
            "n_other": min(base_other, 2 if productive else 1),
            "same_murcko_cap": max(0, _cfg_int("deepen_same_murcko_dock_cap", 12)),
            "ban_champ_murcko": False,
            "n_near_miss_tight": int(n_near_miss_tight),
            "productive": productive,
            "escape_timed_out": False,
            "rsi": rsi_i,
        }

    # escape — sterile after polish, or forced pivot after deepen max RSI.
    escape_floor = max(base_escape_floor, 5)
    n_hop = base_hop
    n_other = base_other
    same_cap = max(0, _cfg_int("same_murcko_dock_cap", 8))
    n_focus = min(base_focus, max(0, _cfg_int("diversify_focus_dock_slots", 2)))
    n_near = min(base_near, max(0, _cfg_int("diversify_near_miss_dock_slots", 2)))
    n_family = min(
        base_family, max(0, _cfg_int("diversify_family_f_dock_slots", 2))
    )
    n_champ = min(
        base_champ,
        max(0, _cfg_int("diversify_champion_lineage_dock_slots", 1)),
    )
    ban_champ = False
    if deepen_expired:
        escape_floor = max(
            escape_floor, _cfg_int("pivot_escape_floor_dock_slots", 8)
        )
        n_hop = max(n_hop, _cfg_int("pivot_escape_hop_dock_slots", max(base_hop, 6)))
        n_other = max(
            n_other, _cfg_int("pivot_other_murcko_f_dock_slots", max(base_other, 6))
        )
        # High-RSI pivot: starve the leader fortress (no config change required).
        n_champ = 0
        n_family = 0
        ban_champ = True
        same_cap = 0
    return {
        "mode": mode,
        "plateau_escape": True,
        "escape_floor": escape_floor,
        "n_focus": n_focus,
        "n_near": n_near,
        "n_family": n_family,
        "n_champ": n_champ,
        "n_hop": n_hop,
        "n_other": n_other,
        "same_murcko_cap": same_cap,
        "ban_champ_murcko": ban_champ,
        "n_near_miss_tight": int(n_near_miss_tight),
        "productive": productive,
        "escape_timed_out": deepen_expired,
        "rsi": rsi_i,
    }


def _partition_escape_priority_tools(
    tool_children: list,
) -> tuple[list, list]:
    """Split tool children into escape-hop priority vs the rest (stable order)."""
    priority: list = []
    rest: list = []
    for item in tool_children or []:
        name = item[0] if isinstance(item, tuple) and item else None
        if name in _ESCAPE_HOP_DOCK_TOOLS:
            priority.append(item)
        else:
            rest.append(item)
    return priority, rest


def _mcts_policy_from_strategy(strategy: dict | None) -> str | None:
    if not isinstance(strategy, dict):
        return None
    pol = strategy.get("mcts_policy")
    return str(pol) if isinstance(pol, str) and pol else None


def _qed_of_smiles(smiles: str | None) -> float | None:
    """RDKit QED in [0, 1], or None if unparseable."""
    if not isinstance(smiles, str) or not smiles.strip():
        return None
    try:
        from rdkit.Chem import MolFromSmiles, QED

        mol = MolFromSmiles(smiles)
        if mol is None:
            return None
        value = float(QED.qed(mol))
    except Exception:
        return None
    if not (0.0 <= value <= 1.0):
        return None
    return value


def _predicted_f(
    row: dict,
    *,
    weight: float = 10.0,
) -> float | None:
    """Predicted objective f = dock + w*(1-QED).

    Idempotent w.r.t. ``_apply_optimization_metric``: if ``prediction`` is already
    in ``F2_qed_pen`` units (has ``raw_docking_score`` / qed-pen endpoint), return
    ``score`` as-is so we never double-apply the QED penalty.
    """
    pred = row.get("prediction") if isinstance(row.get("prediction"), dict) else {}
    endpoint = str(pred.get("endpoint") or "")
    already_f = endpoint == "F2_qed_pen" or pred.get("raw_docking_score") is not None
    if already_f:
        try:
            return float(pred.get("score"))
        except (TypeError, ValueError):
            return None
    try:
        dock = float(pred.get("score"))
    except (TypeError, ValueError):
        return None
    smi = row.get("canonical_smiles")
    if not isinstance(smi, str):
        proposal = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
        smi = proposal.get("smiles")
    qed = _qed_of_smiles(smi if isinstance(smi, str) else None)
    if qed is None:
        return float(dock)
    return float(dock) + float(weight) * (1.0 - float(qed))


def _pick_near_miss_f_docks(
    scored: list,
    n: int,
    *,
    run_best_f: float | None,
    margin: float = 1.0,
    weight: float = 10.0,
) -> list[dict]:
    """Reserve candidates whose predicted f is within ``margin`` of run-best f.

    Includes explore kids (not just local) so near-miss hops get docked.
    """
    if n < 1 or run_best_f is None:
        return []
    try:
        best = float(run_best_f)
    except (TypeError, ValueError):
        return []
    ceiling = best + float(margin)
    pool: list[tuple[float, str]] = []
    for row in scored:
        if not isinstance(row, dict):
            continue
        cid = row.get("candidate_id")
        if not isinstance(cid, str) or not cid:
            continue
        pred_f = _predicted_f(row, weight=weight)
        if pred_f is None or pred_f > ceiling:
            continue
        pool.append((float(pred_f), cid))
    pool.sort(key=lambda t: (t[0], t[1]))
    out: list[dict] = []
    for pred_f, cid in pool[:n]:
        out.append(
            {
                "candidate_id": cid,
                "reason": (
                    f"near_miss_f_reserve | predicted_f={pred_f:.3f} "
                    f"(within {margin:.2f} of run_best_f={best:.3f})"
                ),
            }
        )
    return out


def _filter_anti_grease(
    scored: list,
    *,
    qed_floor: float,
    best_f: float | None,
) -> tuple[list, dict]:
    """Skip QED ≲ floor unless pred-f beats the run-best (f2_qed_pen shortlist).

    Lower pred score is better. Candidates without a usable QED/score pass through.
    """
    floor = float(qed_floor)
    kept: list = []
    n_skip = 0
    for row in scored:
        if not isinstance(row, dict):
            kept.append(row)
            continue
        pred = row.get("prediction") or {}
        try:
            score = float(pred.get("score"))
        except (TypeError, ValueError):
            kept.append(row)
            continue
        qed = _qed_of_smiles(row.get("canonical_smiles"))
        if qed is not None and qed < floor:
            # Keep greasy only when it improves on the current run-best f.
            if best_f is None or not (score < float(best_f)):
                n_skip += 1
                continue
        kept.append(row)
    info = {
        "qed_floor": floor,
        "best_f": best_f,
        "n_input": len(scored),
        "n_kept": len(kept),
        "n_skipped": n_skip,
    }
    return kept, info


_HQ_LOCAL_TOOLS = ("enum_edits", "aza_scan", "halo_migrate", "ring_contract")
_HQ_BRICS_TOOLS = ("brics_crossover", "brics_replace")


def _high_qed_leader_ids(
    prev_dir: Path | None, qed_floor: float
) -> tuple[set[str], dict[str, str]]:
    """Previous-round high-QED elite / QED-niche parent IDs (+ SMILES map)."""
    ids: set[str] = set()
    smiles_by_id: dict[str, str] = {}
    if prev_dir is None or not prev_dir.is_dir():
        return ids, smiles_by_id
    floor = float(qed_floor)
    elites_path = prev_dir / "elites.json"
    if elites_path.is_file():
        try:
            payload = json.loads(elites_path.read_text(encoding="utf-8"))
            high: list[tuple[float, str, str]] = []
            for m in payload.get("members") or []:
                if not isinstance(m, dict):
                    continue
                cid = m.get("candidate_id")
                smi = m.get("smiles") or m.get("canonical_smiles")
                if not isinstance(cid, str) or not cid:
                    continue
                if isinstance(smi, str) and smi:
                    smiles_by_id[cid] = smi
                qed = _qed_of_smiles(smi if isinstance(smi, str) else None)
                if qed is None or qed < floor:
                    continue
                try:
                    score = float(m.get("score"))
                except (TypeError, ValueError):
                    continue
                high.append((score, cid, smi if isinstance(smi, str) else ""))
            if high:
                high.sort(key=lambda t: (t[0], t[1]))
                # Best high-QED elite + up to two more runners-up.
                for _, cid, smi in high[:3]:
                    ids.add(cid)
                    if smi:
                        smiles_by_id[cid] = smi
        except Exception:
            pass
    niches_path = prev_dir / "niche_slots.json"
    if niches_path.is_file():
        try:
            payload = json.loads(niches_path.read_text(encoding="utf-8"))
            for slot in payload.get("slots") or []:
                if not isinstance(slot, dict):
                    continue
                if slot.get("kind") != "qed":
                    continue
                sid = slot.get("seed_id")
                smi = slot.get("smiles")
                if isinstance(sid, str) and sid:
                    ids.add(sid)
                    if isinstance(smi, str) and smi:
                        smiles_by_id[sid] = smi
        except Exception:
            pass
    return ids, smiles_by_id


def _proposal_tool_family(proposal: dict | None) -> str:
    """Classify proposal origin for high-QED reserve admission."""
    if not isinstance(proposal, dict):
        return "unknown"
    hyp = proposal.get("hypothesis")
    if isinstance(hyp, str) and hyp:
        head = hyp.split("|", 1)[0].strip().lower()
        if head in _HQ_LOCAL_TOOLS or head in _HQ_BRICS_TOOLS:
            return head
        if head.startswith("tool_carryover"):
            # tool_carryover|from=enum_edits|...
            for part in hyp.split("|"):
                if part.startswith("from="):
                    src = part.split("=", 1)[1].strip().lower()
                    if src in _HQ_LOCAL_TOOLS or src in _HQ_BRICS_TOOLS:
                        return src
        # Designer local SAR: free-text hypothesis, not a tool prefix.
        if head and head not in {"explore", "diverse"} and "=" not in head:
            return "local"
    mode = proposal.get("mode")
    if mode == "local":
        return "local"
    return "unknown"


def _proposal_parent_smiles(
    proposal: dict | None, smiles_by_id: dict[str, str]
) -> list[str]:
    """Best-effort parent SMILES for similarity gating."""
    out: list[str] = []
    if not isinstance(proposal, dict):
        return out
    for key in ("parent_smiles", "parent"):
        value = proposal.get(key)
        if isinstance(value, str) and value.strip() and "=" not in value[:8]:
            # Avoid treating hypothesis fragments as SMILES.
            if any(ch.isalpha() for ch in value):
                out.append(value.strip())
    for pid in _proposal_parent_ids(proposal):
        smi = smiles_by_id.get(pid)
        if isinstance(smi, str) and smi:
            out.append(smi)
    hyp = proposal.get("hypothesis")
    if isinstance(hyp, str):
        for token in ("parent=", "parent_a=", "parent_b="):
            if token not in hyp:
                continue
            for part in hyp.split("|"):
                if part.startswith(token):
                    smi = part.split("=", 1)[1].strip()
                    if smi:
                        out.append(smi)
    # Deduplicate while preserving order.
    seen: set[str] = set()
    uniq: list[str] = []
    for smi in out:
        if smi not in seen:
            seen.add(smi)
            uniq.append(smi)
    return uniq


def _parent_similarity(child_smiles: str | None, parent_smiles: list[str]) -> float | None:
    if not isinstance(child_smiles, str) or not child_smiles or not parent_smiles:
        return None
    try:
        from docking_selection.fingerprints import Fingerprinter
        from rdkit import DataStructs

        fp = Fingerprinter()
        child_fp = fp.fingerprint(child_smiles)
        best = None
        for smi in parent_smiles:
            try:
                parent_fp = fp.fingerprint(smi)
            except ValueError:
                continue
            sim = float(DataStructs.TanimotoSimilarity(child_fp, parent_fp))
            if best is None or sim > best:
                best = sim
        return best
    except Exception:
        return None


def _pick_high_qed_leader_docks(
    scored: list,
    leader_ids: set[str],
    n: int,
    *,
    min_parent_similarity: float = 0.6,
    brics_slots: int = 0,
    leader_smiles_by_id: dict[str, str] | None = None,
) -> list[dict]:
    """Reserve ChemProp-ranked children of high-QED leaders for docking.

    Main seats admit only local / enum / aza / halo (and ring_contract) children
    with parent similarity ≥ ``min_parent_similarity``. BRICS products use a
    separate experimental quota (``brics_slots``), not the main reserve.
    """
    if (n < 1 and brics_slots < 1) or not leader_ids:
        return []
    smiles_by_id = dict(leader_smiles_by_id or {})
    local_pool: list[tuple[float, str, float | None]] = []
    brics_pool: list[tuple[float, str, float | None]] = []
    for row in scored:
        if not isinstance(row, dict):
            continue
        proposal = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
        parents = _proposal_parent_ids(proposal)
        if not parents.intersection(leader_ids):
            continue
        cid = row.get("candidate_id")
        if not isinstance(cid, str) or not cid:
            continue
        pred = row.get("prediction") or {}
        try:
            score = float(pred.get("score"))
        except (TypeError, ValueError):
            continue
        family = _proposal_tool_family(proposal)
        child_smi = row.get("canonical_smiles") or proposal.get("smiles")
        parent_smis = _proposal_parent_smiles(proposal, smiles_by_id)
        sim = _parent_similarity(
            child_smi if isinstance(child_smi, str) else None, parent_smis
        )
        if family in _HQ_BRICS_TOOLS:
            brics_pool.append((score, cid, sim))
            continue
        if family not in _HQ_LOCAL_TOOLS and family != "local":
            continue
        if sim is not None and sim < float(min_parent_similarity):
            continue
        # Require similarity when computable; if unknown, keep local-like tools only.
        local_pool.append((score, cid, sim))
    local_pool.sort(key=lambda t: (t[0], t[1]))
    brics_pool.sort(key=lambda t: (t[0], t[1]))
    out: list[dict] = []
    used: set[str] = set()
    for score, cid, sim in local_pool[: max(0, n)]:
        used.add(cid)
        sim_bit = f", parent_sim={sim:.2f}" if sim is not None else ""
        out.append({
            "candidate_id": cid,
            "reason": (
                f"high_qed_leader_reserve | predicted={score:.3f}{sim_bit} "
                f"(local-like child of high-QED leader/niche)"
            ),
        })
    for score, cid, sim in brics_pool:
        if len([1 for r in out if "brics_experimental" in r["reason"]]) >= max(0, brics_slots):
            break
        if cid in used:
            continue
        used.add(cid)
        sim_bit = f", parent_sim={sim:.2f}" if sim is not None else ""
        out.append({
            "candidate_id": cid,
            "reason": (
                f"high_qed_leader_reserve|brics_experimental | predicted={score:.3f}"
                f"{sim_bit} (experimental BRICS quota)"
            ),
        })
    return out


def _pick_qed_plateau_high_qed_probe(
    pool, attempts, batch, *, best, qed_floor, min_similarity, metric, eligible, excluded_parents,
):
    if best is None:
        return []
    parent_ids = {(row.get("proposal") or {}).get("parent_id") for row in pool} - excluded_parents

    measured = {}
    for attempt in attempts:
        cid = attempt["candidate_id"]
        if cid not in parent_ids or attempt.get("status") != "completed" or attempt.get("is_synthetic"):
            continue
        raw = (attempt.get("measurement") or {}).get("score")
        smiles = attempt.get("canonical_smiles")
        if raw is None or not smiles:
            continue
        qed = metric.qed_of(smiles)
        if qed >= qed_floor:
            score = metric.from_docking(raw, qed=qed)
            if score <= best + 1.0:
                measured[cid] = (smiles, score)

    candidates = {
        row["candidate_id"]: row for row in pool
        if (row.get("proposal") or {}).get("parent_id") in measured and eligible(row["canonical_smiles"])
    }
    ranked = _pick_high_qed_leader_docks(
        list(candidates.values()), set(measured), n=len(candidates), min_parent_similarity=min_similarity,
        leader_smiles_by_id={cid: smiles for cid, (smiles, _) in measured.items()},
    )
    for pick in ranked:
        parent_id = candidates[pick["candidate_id"]]["proposal"]["parent_id"]
        smiles, score = measured[parent_id]
        admitted = batch.admit("qed_high_qed_probe", [{
            **pick, "parent_id": parent_id, "parent_score": score, "family": batch.key(smiles),
            "selection_basis": "high_qed_leader",
        }])
        if admitted:
            return admitted
    return []


def _prev_best_and_rsi(prev_dir: Path | None) -> tuple[float | None, int]:
    """Best known f (seeds ∪ docks) + strategy RSI from the previous round."""
    if prev_dir is None or not prev_dir.is_dir():
        return None, 0
    best = None
    rsi = 0
    elites_path = prev_dir / "elites.json"
    analysis_path = prev_dir / "docking_analysis.json"
    if analysis_path.is_file():
        try:
            analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
            improvement = analysis.get("improvement") or {}
            rsi = int(improvement.get("rounds_since_improvement") or 0)
            known = improvement.get("best_known_f") or improvement.get("best_so_far")
            if isinstance(known, dict) and known.get("score") is not None:
                best = float(known["score"])
            seed = improvement.get("seed_baseline")
            if isinstance(seed, dict) and seed.get("score") is not None:
                seed_score = float(seed["score"])
                if best is None or seed_score < best:
                    best = seed_score
        except Exception:
            pass
    if best is None and elites_path.is_file():
        try:
            payload = json.loads(elites_path.read_text(encoding="utf-8"))
            for m in payload.get("members") or []:
                if not isinstance(m, dict):
                    continue
                try:
                    score = float(m.get("score"))
                except (TypeError, ValueError):
                    continue
                if best is None or score < best:
                    best = score
        except Exception:
            pass
    return best, rsi


def _active_campaign_adjustment(run_dir: Path, round_id: int) -> str | None:
    """Read the opt-in, round-scoped search adjustment for this campaign."""
    path = run_dir / "campaign_adjustment.json"
    if not path.is_file():
        return None
    adjustment = json.loads(path.read_text(encoding="utf-8"))
    first = adjustment["first_round"]
    last = adjustment["last_round"]
    if not first <= round_id <= last:
        return None
    policy = adjustment["policy"]
    if policy == "qed_scout" and round_id > first:
        baseline = adjustment["baseline_objective"]
        for prior in range(first, round_id):
            metrics_path = run_dir / f"round_{prior:03d}" / "round_metrics.json"
            if metrics_path.is_file():
                metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
                score = metrics.get("best_objective_this_round")
                if score is not None and score < baseline - 1e-6:
                    return None
    if policy not in {"qed_scout", "enum_parent_mix"}:
        raise ValueError(f"Unknown campaign adjustment: {policy}")
    return policy


def _effective_enum_grow_me_slots(
    settings: dict,
    *,
    best_dock: float | None,
    rounds_since_improvement: int,
) -> tuple[int, dict]:
    """Base reserve, optionally bumped in near-threshold plateau campaign mode.

    f2_qed_pen never takes the LE-style campaign bump: soft_threshold≈−11.5 with
    offset 1.5 keeps almost every QED-pen run “near threshold”, so grow_me would
    otherwise consume the entire docking budget on mid-tier Me/F growth.
    """
    base = int(settings.get("enum_grow_me_dock_slots") or 0)
    info = {
        "active": False,
        "base_slots": base,
        "slots": base,
        "best_dock": best_dock,
        "rounds_since_improvement": rounds_since_improvement,
    }
    if str(settings.get("display_score") or "") == "f2_qed_pen":
        info["reason"] = "f2_qed_pen_disables_campaign_grow_me_bump"
        return base, info
    if not settings.get("campaign_mode_enabled", False):
        return base, info
    soft = settings.get("soft_threshold")
    try:
        soft_f = float(soft) if soft is not None else None
    except (TypeError, ValueError):
        soft_f = None
    try:
        from strategy_planner.strategist import (
            DEFAULT_CAMPAIGN_BEST_OFFSET,
            DEFAULT_CAMPAIGN_ENUM_GROW_ME_SLOTS,
            is_near_threshold_campaign,
        )
        from strategy_planner.rules import PLATEAU_ROUNDS

        offset = float(
            settings.get("campaign_best_offset", DEFAULT_CAMPAIGN_BEST_OFFSET)
        )
        min_rsi = int(settings.get("campaign_min_rsi", PLATEAU_ROUNDS))
        active = is_near_threshold_campaign(
            best_dock=best_dock,
            soft_threshold=soft_f,
            rounds_since_improvement=rounds_since_improvement,
            min_rsi=min_rsi,
            best_offset=offset,
        )
    except Exception:
        return base, info
    info["soft_threshold"] = soft_f
    info["active"] = bool(active)
    if not active:
        return base, info
    bumped = int(
        settings.get(
            "campaign_enum_grow_me_dock_slots",
            DEFAULT_CAMPAIGN_ENUM_GROW_ME_SLOTS,
        )
    )
    slots = max(base, bumped)
    info["slots"] = slots
    return slots, info


def _chemprop_ceiling_batch_cap(scored, config, base_cap: int) -> tuple[int, int]:
    """Raise selection batch size when any ChemProp score is in the ceiling band.

    Returns ``(batch_cap, n_ceiling)``. Disabled when ceiling knobs are unset.
    """
    threshold = getattr(config, "chemprop_ceiling_threshold", None)
    ceiling_batch = getattr(config, "chemprop_ceiling_batch_size", None)
    if threshold is None or ceiling_batch is None:
        return int(base_cap), 0
    n_ceiling = 0
    for row in scored:
        prediction = row.get("prediction") or {}
        score = prediction.get("score")
        if score is None:
            continue
        try:
            value = float(score)
        except (TypeError, ValueError):
            continue
        if value <= float(threshold):
            n_ceiling += 1
    if n_ceiling <= 0:
        return int(base_cap), 0
    return max(int(base_cap), int(ceiling_batch)), n_ceiling


def _rsi_scaled_selection_config(base_cfg, *, rsi: int, settings: dict):
    """Raise novelty weight as RSI climbs; take the mass from potency.

    Knobs (planner settings):
      novelty_rsi_start / novelty_rsi_full / novelty_rsi_max_weight
    At RSI≤start keep baseline weights; by RSI≥full novelty reaches max_weight
    (capped) while potency shrinks. Diversity is left alone.
    """
    from dataclasses import replace

    try:
        start = int(settings.get("novelty_rsi_start", 3) or 3)
    except (TypeError, ValueError):
        start = 3
    try:
        full = int(settings.get("novelty_rsi_full", 12) or 12)
    except (TypeError, ValueError):
        full = 12
    full = max(start + 1, full)
    try:
        max_nov = float(settings.get("novelty_rsi_max_weight", 0.40) or 0.40)
    except (TypeError, ValueError):
        max_nov = 0.40
    max_nov = max(0.0, min(1.0, max_nov))
    rsi_i = max(0, int(rsi or 0))
    if rsi_i <= start or max_nov <= float(getattr(base_cfg, "w_novelty", 0) or 0):
        return base_cfg, {
            "scaled": False,
            "rsi": rsi_i,
            "w_novelty": float(base_cfg.w_novelty),
            "w_potency": float(base_cfg.w_potency),
        }
    t = min(1.0, (rsi_i - start) / float(full - start))
    base_nov = float(base_cfg.w_novelty)
    target_nov = base_nov + t * (max_nov - base_nov)
    # Keep potency+diversity > 0 for SelectionConfig validation.
    pot = float(base_cfg.w_potency)
    div = float(base_cfg.w_diversity)
    bump = max(0.0, target_nov - base_nov)
    new_pot = max(0.05, pot - bump)
    # If potency couldn't absorb the full bump, clip novelty.
    absorbed = pot - new_pot
    new_nov = base_nov + absorbed
    new_cfg = replace(base_cfg, w_potency=new_pot, w_novelty=new_nov, w_diversity=div)
    return new_cfg, {
        "scaled": True,
        "rsi": rsi_i,
        "t": t,
        "w_novelty": new_nov,
        "w_potency": new_pot,
        "w_diversity": div,
        "novelty_rsi_start": start,
        "novelty_rsi_full": full,
        "novelty_rsi_max_weight": max_nov,
    }


def _select(selector, candidates, limit, context=None):
    """Validate the adapter's shortlist before it can consume docking slots.

    A selector that sets ``uses_context`` also receives the round's provenance and docking
    history (``context`` is a callable so it is only built when selection actually runs). If it
    offers ``select_detailed`` it may return ``(selection, report)``; the report is for the
    Critic and never affects which molecules are docked.
    """
    report = None
    if getattr(selector, "uses_context", False):
        context = context() if callable(context) else context
        if hasattr(selector, "select_detailed"):
            selection, report = selector.select_detailed(candidates, limit, context)
        else:
            selection = selector.select(candidates, limit, context)
    else:
        selection = selector.select(candidates, limit)
    if not isinstance(selection, list) or len(selection) > limit:
        raise ValueError("Selection exceeds the docking budget or batch limit")
    allowed, seen = {r["candidate_id"] for r in candidates}, set()
    for row in selection:
        if not isinstance(row, dict) or set(row) != {"candidate_id", "reason"}:
            raise ValueError("Selection requires candidate_id and reason")
        cid = row["candidate_id"]
        if cid not in allowed or cid in seen or not isinstance(row["reason"], str):
            raise ValueError("Selection contains an unknown, ineligible, or duplicate candidate")
        seen.add(cid)
    return selection, report


def _validate_dock(result):
    Measurement(**result["measurement"])
    if not isinstance(result.get("artifacts"), dict):
        raise ValueError("Docking result must declare its artifacts")
    encode(result)
    return result


def _predict_batch(store, rid, predictor, rows, stage, progress=None):
    """Checkpoint a batch before distributing scores to the existing per-molecule ledger.

    A restart between those writes reuses the batch. Recorded failures remain
    failures, just as with the single-molecule predictor.
    """
    pending = [r for r in rows if r["eligible"] and
               (store.stage(rid, f"prediction:{r['candidate_id']}") or {}).get("status")
               not in {"completed", "failed"}]
    if not pending:
        _notify(progress, "Scoring: no new predictions needed; using saved outcomes.", kind="stage",
                stage="prediction_batch", state="saved")
        return

    def predict():
        values = predictor.predict_many([r["canonical_smiles"] for r in pending])
        if len(values) != len(pending):
            raise ValueError("Batch prediction count differs from input count")
        # Validate the whole result before associating any values with identities.
        return {row["candidate_id"]: Measurement(**value.to_dict()).to_dict()
                for row, value in zip(pending, values)}

    name = "prediction_batch"
    previous = store.stage(rid, name)
    if previous and previous["status"] == "failed":
        _notify(progress, "Scoring: retaining the earlier batch failure; no automatic retry.")
        status, values = "failed", {r["candidate_id"]: previous["payload"] for r in pending}
    else:
        try:
            values = stage(name, predict, label=f"Scoring batch ({len(pending)} molecules)")
            status = "completed"
        except Exception as exc:
            status, values = "failed", {r["candidate_id"]: {"error_type": type(exc).__name__} for r in pending}
    for row in pending:
        store.set_stage(rid, f"prediction:{row['candidate_id']}", status, values[row["candidate_id"]])


def _optimization_metric(components):
    metric = getattr(components, "optimization_metric", None)
    if metric is not None:
        return metric
    from docking_selection.optimization_metric import OptimizationMetric

    return OptimizationMetric()


def _apply_optimization_metric(scored, components):
    """Rewrite prediction scores into the run's optimization metric (selection/budget ranking)."""
    metric = _optimization_metric(components)
    if getattr(metric, "is_identity", True):
        return scored
    out = []
    for row in scored:
        pred = row.get("prediction") or {}
        if not isinstance(pred, dict) or "score" not in pred:
            out.append(row)
            continue
        try:
            transformed = metric.transform_measurement(
                pred, smiles=row.get("canonical_smiles")
            )
        except ValueError:
            # Unparseable SMILES / missing QED: keep raw docking prediction rather than drop.
            out.append(row)
            continue
        out.append({**row, "prediction": transformed})
    return out


def _pose_reports_settings(components) -> dict:
    settings = getattr(getattr(components, "generator", None), "planner_settings", None) or {}
    block = settings.get("pose_reports")
    return block if isinstance(block, dict) else {}


def _maybe_write_pose_report(work: Path, result: dict, components) -> None:
    """Write pose_report.json after a successful dock when planner.pose_reports.enabled."""
    if (result or {}).get("status") != "completed":
        return
    pose_settings = _pose_reports_settings(components)
    if not pose_settings.get("enabled"):
        return
    try:
        from docking_selection.pose_report import write_pose_report

        score = (result.get("measurement") or {}).get("score")
        smiles = result.get("canonical_smiles") or (result.get("candidate") or {}).get(
            "canonical_smiles"
        )
        write_pose_report(work, score=score, smiles=smiles)
    except Exception:
        # Pose IFP must never fail the docking stage.
        pass


def _dock(store, config, components, candidate, run_dir, progress=None):
    """Reserve one attempt, or recover an existing attempt without docking again."""
    # A cached score is reusable only for the same structure and calculation settings.
    key = digest({"smiles": candidate["canonical_smiles"],
                  "chemistry": components.chemistry.signature, "docking": components.docker.signature})
    work = run_dir / "docking" / key
    work.mkdir(parents=True, exist_ok=True)
    previous = store.attempt(key)
    if previous:
        if previous["status"] != "running":
            _notify(progress, f"Docking: using saved attempt ({previous['status']}).")
            if previous.get("status") == "completed":
                _maybe_write_pose_report(work, previous, components)
            return previous
        # A running reservation may have survived a crash after the worker finished.
        _notify(progress, "Docking: recovering a reserved attempt; no new calculation.")
        recovered = components.docker.recover(candidate["canonical_smiles"], work)
        if recovered is not None:
            result = {**previous, **_validate_dock(recovered), "status": "completed", "recovered": True}
        else:
            result = {**previous, "status": "interrupted", "error_type": "InterruptedAttempt",
                      "recovery_note": "No complete result found; attempt remains charged and is not repeated."}
        result["finished_at"] = now()
        store.finish(key, result)
        if result.get("status") == "completed":
            _maybe_write_pose_report(work, {**result, "canonical_smiles": candidate["canonical_smiles"]}, components)
        return result
    # Charge the slot before starting native work; failures do not refund it.
    reserved = store.reserve(config.round_id, key, candidate, config.docking_budget,
                             budget_round_id=config.budget_round_id)
    if reserved is None:
        _notify(progress, "Docking skipped: the attempt budget is exhausted.")
        return None
    backend = "synthetic demo" if components.docker.signature.get("is_synthetic") else "docking"
    _notify(progress, f"Starting a new {backend} calculation for {candidate['candidate_id']}.")
    started = time.monotonic()
    try:
        observed = _validate_dock(components.docker.dock(candidate["canonical_smiles"], work))
        result = {**reserved, **observed, "status": "completed"}
    except Exception as exc:
        result = {**reserved, "status": "failed", "error_type": type(exc).__name__}
    # KeyboardInterrupt/SystemExit leave a reserved attempt for recovery on restart.
    result.update(finished_at=now(), elapsed_seconds=time.monotonic() - started)
    store.finish(key, result)
    if result.get("status") == "completed":
        _maybe_write_pose_report(
            work,
            {**result, "canonical_smiles": candidate["canonical_smiles"]},
            components,
        )
    return result


def _execute_round(store, config, components, run_dir, directory, progress=None):
    """Run checkpointed stages and return the round's final status."""
    rid = config.round_id
    # Bind this round once. Lambdas defer adapter calls until _stage checks its cache.
    stage = partial(_stage, store, rid, progress=progress)

    # 1. Register starting molecules so generated edits can refer to their parent IDs.
    # Seeds provide context; docking a seed is an explicit, budgeted option.
    seeds = []
    for smiles in config.seeds:
        row = components.chemistry.screen(smiles)
        row.update(candidate_id=molecule_id(row["canonical_smiles"]), role="seed")
        store.add_molecule(0, row)
        seeds.append(row)
    control_path = run_dir / "campaign_supervision.json"
    control = json.loads(control_path.read_text(encoding="utf-8")) if control_path.is_file() else {}
    parent_cutoff = control.get("nomination_parent_cutoff")
    nomination_anchors = []
    if rid == 1 and parent_cutoff is not None:
        for seed in seeds:
            if not seed["eligible"]:
                raise ValueError("Nomination anchor seeds must pass chemical screening")
            result = stage(
                f"nomination_anchor:{seed['candidate_id']}",
                lambda: _dock(store, config, components, seed, run_dir, progress),
                label="Nomination anchor docking",
            )
            if result:
                nomination_anchors.append(result)
        write_json(directory / "nomination_anchors.json", nomination_anchors)
    baseline_result = None
    if config.dock_seed_baseline:
        seed = seeds[0]
        if not seed["eligible"]:
            raise ValueError("The baseline seed must pass chemical screening")
        # Persist the reference separately from chemical parentage. Diverse/explore
        # proposals can compare to this seed without pretending they are local edits.
        baseline = stage("seed_baseline", lambda: {
            "candidate_id": seed["candidate_id"], "canonical_smiles": seed["canonical_smiles"],
            "evaluation_role": "seed_baseline"})
        baseline_result = stage(f"baseline_docking:{seed['candidate_id']}",
                                lambda: _dock(store, config, components, baseline, run_dir, progress),
                                label="Seed baseline docking")
    if store.remaining(config.docking_budget, config.budget_round_id) <= 0 and not store.stage(rid, "generation"):
        _notify(progress, "Docking budget exhausted; skipping generation, scoring, and docking.", kind="budget")
        return "budget_exhausted"

    # 2. Optional Strategy Planner (team Designer) → RoundSpec + worker packets.
    context = {"target": config.target, "max_proposals": config.max_proposals,
               "seed": config.seed, "seeds": seeds,
               "previous_results": [{k: a.get(k) for k in ("candidate_id", "canonical_smiles", "status", "measurement")}
                                    for a in [attempt for attempt in store.attempts()
                                              if attempt["round_id"] < rid][-20:]]}
    signature = components.generator.signature
    backend = signature.get("backend")
    planner_settings = getattr(components.generator, "planner_settings", None)
    campaign_adjustment = _active_campaign_adjustment(run_dir, rid)
    planned_dock_k = None
    plan_payload = None
    if backend == "team_molecular_designer_v1" and planner_settings and planner_settings.get("enabled", True):
        from .planning import build_planner_request, plan_round

        def _plan():
            from strategy_planner.tools import default_plateau_shortlist_size

            from .plateau_reseed import (
                build_plateau_reseed_picks,
                collect_prior_reseed_smiles,
                failed_reseed_artifact,
                leader_cluster_ids,
                picks_to_artifact,
                should_plateau_reseed,
            )

            prev_dir = None
            if config.round_id > 1:
                prev_dir = run_dir / f"round_{config.round_id - 1:03d}"
            max_rounds = int(planner_settings.get("max_rounds", 10))
            feedback = {"status": "disabled", "critique": planner_settings.get("critique")}
            if planner_settings.get("use_previous_critic", False):
                from .planner_feedback import previous_critic

                critic_interval = None
                evaluation = getattr(components, "evaluation", None)
                if evaluation is not None:
                    critic_interval = getattr(evaluation, "critic_interval", None)
                feedback = previous_critic(
                    store.db,
                    config.round_id,
                    critic_interval=critic_interval,
                )
            from strategy_planner.campaign_inbox import (
                inbox_force_escape_rounds,
                load_campaign_inbox,
            )
            from strategy_planner.escape_budget import (
                load_force_rounds,
                write_force_rounds,
            )

            inbox_early = load_campaign_inbox(run_dir)
            inbox_escape_n = inbox_force_escape_rounds(inbox_early)
            state_escape_n = load_force_rounds(run_dir)
            # One-shot: move config/meta force_escape_rounds into the state file,
            # then clear the setting so it cannot re-latch escape every round.
            cfg_escape_n = int(planner_settings.get("force_escape_rounds") or 0)
            if cfg_escape_n > 0:
                if cfg_escape_n > state_escape_n:
                    write_force_rounds(run_dir, cfg_escape_n)
                    state_escape_n = cfg_escape_n
                planner_settings["force_escape_rounds"] = 0
            force_escape_n = max(state_escape_n, inbox_escape_n)
            # Planner dock_k should match escape-raised caps when phase_a/force is on.
            plan_best, plan_rsi = _prev_best_and_rsi(prev_dir)
            plan_escape = _peek_escape_decision(
                run_dir=run_dir,
                settings=planner_settings,
                prev_dir=prev_dir,
                best_score=plan_best,
                rounds_since_improvement=plan_rsi,
            )
            plan_budget, plan_batch = _effective_escape_dock_caps(
                planner_settings,
                config,
                escape_active=(bool(plan_escape.active) or force_escape_n > 0) and not (
                    not campaign_adjustment and _qed_plateau_active(planner_settings, plan_rsi)
                ),
                escape_reason=plan_escape.reason,
            )
            request = build_planner_request(
                round_id=f"r{config.round_id}",
                round_index=config.round_id,
                target=config.target,
                soft_threshold=planner_settings.get("soft_threshold"),
                max_propose=config.max_proposals,
                max_dock_k=min(
                    plan_batch,
                    max(0, store.remaining(plan_budget, config.budget_round_id)),
                ),
                max_rounds=max_rounds,
                rounds_remaining=max(0, max_rounds - config.round_id + 1),
                starter_seeds=seeds,
                previous_round_dir=prev_dir,
                critique=feedback["critique"],
                mw=(components.chemistry.limits["min_mw"], components.chemistry.limits["max_mw"]),
                max_heavy_atoms=components.chemistry.limits.get("max_heavy_atoms"),
                known_scores=getattr(components.generator, "known_seed_scores", None),
                niche_local_patience=int(planner_settings.get("niche_local_patience", 4)),
                niche_max_similarity_to_leader=float(
                    planner_settings.get("niche_max_similarity_to_leader", 0.70)
                ),
                qed_niche_slots=int(planner_settings.get("qed_niche_slots", 0)),
                qed_niche_floor=float(planner_settings.get("qed_niche_floor", 0.55)),
                diversity_niche_qed_floor=(
                    None
                    if planner_settings.get("diversity_niche_qed_floor") is None
                    else float(planner_settings["diversity_niche_qed_floor"])
                ),
                max_locals_on_leader_scaffold=int(
                    planner_settings.get("max_locals_on_leader_scaffold", 2)
                ),
                incubate_enabled=bool(planner_settings.get("incubate_enabled", False)),
                incubate_reserved_local_seats=int(
                    planner_settings.get("incubate_reserved_local_seats", 0)
                ),
                incubate_dock_ceil=float(
                    planner_settings.get("incubate_dock_ceil", -9.5)
                ),
                incubate_qed_floor=float(
                    planner_settings.get("incubate_qed_floor", 0.75)
                ),
                incubate_f_margin=float(
                    planner_settings.get("incubate_f_margin", 0.5)
                ),
                incubate_max_parents=int(
                    planner_settings.get("incubate_max_parents", 4)
                ),
                incubate_ttl_rounds=int(
                    planner_settings.get("incubate_ttl_rounds", 3)
                ),
                mcts_enabled=bool(planner_settings.get("mcts_enabled", False)),
                mcts_explore_c=float(planner_settings.get("mcts_explore_c", 1.4)),
                mcts_dock_leaf_n=int(planner_settings.get("mcts_dock_leaf_n", 24)),
                mcts_explore_reserve_frac=float(
                    planner_settings.get("mcts_explore_reserve_frac", 0.25)
                ),
                mcts_reward_baseline=(
                    None
                    if planner_settings.get("mcts_reward_baseline") is None
                    else float(planner_settings["mcts_reward_baseline"])
                ),
                mcts_macro_enabled=bool(
                    planner_settings.get("mcts_macro_enabled", False)
                ),
                mcts_escape_rsi=int(planner_settings.get("mcts_escape_rsi", 3)),
                mcts_reseed_rsi=int(planner_settings.get("mcts_reseed_rsi", 6)),
                mcts_macro_global_grace=int(
                    planner_settings.get("mcts_macro_global_grace", 2)
                ),
                mcts_escape_sticky_rounds=int(
                    planner_settings.get("mcts_escape_sticky_rounds", 2)
                ),
                mcts_escape_landing_cooldown=int(
                    planner_settings.get("mcts_escape_landing_cooldown", 1)
                ),
                mcts_escape_fail_latch=bool(
                    planner_settings.get("mcts_escape_fail_latch", True)
                ),
                mcts_escape_credit_margin=float(
                    planner_settings.get("mcts_escape_credit_margin", 1.0)
                ),
                champion_deplete_force_escape=bool(
                    planner_settings.get("champion_deplete_force_escape", True)
                ),
                champion_deplete_escape_rsi=int(
                    planner_settings.get("champion_deplete_escape_rsi", 2)
                ),
                champion_stall_escape_rsi=int(
                    planner_settings.get("champion_stall_escape_rsi", 8)
                ),
                parent_board_enabled=bool(
                    planner_settings.get("parent_board_enabled", False)
                ),
                parent_board_max_rows=int(
                    planner_settings.get("parent_board_max_rows", 32)
                ),
                parent_board_focus_k=int(
                    planner_settings.get("parent_board_focus_k", 4)
                ),
                allocation_memory_enabled=bool(
                    planner_settings.get("allocation_memory_enabled", False)
                ),
                allocation_memory_max_rows=int(
                    planner_settings.get("allocation_memory_max_rows", 8)
                ),
                qed_polish_rounds=int(
                    planner_settings.get("qed_polish_rounds", 6)
                ),
                plateau_deepen_max_rsi=int(
                    planner_settings.get("plateau_deepen_max_rsi", 12)
                ),
                escape_phase_a_margin=float(
                    planner_settings.get("escape_phase_a_margin", 0.8)
                ),
                escape_soft_relative_to_frontier=bool(
                    planner_settings.get("escape_soft_relative_to_frontier", False)
                ),
                escape_frontier_horizon=float(
                    planner_settings.get("escape_frontier_horizon", 2.5)
                ),
                novelty_rsi_start=int(
                    planner_settings.get("novelty_rsi_start", 3)
                ),
                novelty_rsi_full=int(
                    planner_settings.get("novelty_rsi_full", 12)
                ),
                novelty_rsi_max_weight=float(
                    planner_settings.get("novelty_rsi_max_weight", 0.40)
                ),
                best_f_pin_rsi=int(planner_settings.get("best_f_pin_rsi", 12)),
                qed_recovery_ttl=int(
                    planner_settings.get("qed_recovery_ttl", 3)
                ),
                diversify_focus_max_delta_f=float(
                    planner_settings.get("diversify_focus_max_delta_f", 1.25)
                ),
                lineage_rsi_half_life=(
                    None
                    if planner_settings.get("lineage_rsi_half_life") is None
                    else float(planner_settings["lineage_rsi_half_life"])
                ),
                lineage_rsi_hard_patience=int(
                    planner_settings.get("lineage_rsi_hard_patience", 20)
                ),
                lineage_dock_half_life=(
                    None
                    if planner_settings.get("lineage_dock_half_life") is None
                    else float(planner_settings["lineage_dock_half_life"])
                ),
                lineage_dock_hard_cap=int(
                    planner_settings.get("lineage_dock_hard_cap", 64)
                ),
                lineage_effort_metric=str(
                    planner_settings.get("lineage_effort_metric", "n_docked")
                    or "n_docked"
                ),
                campaign_mode_enabled=bool(
                    planner_settings.get("campaign_mode_enabled", True)
                ),
                objective=str(
                    planner_settings.get("objective", "strong_diverse_lineages")
                ),
                objective_prompt=planner_settings.get("objective_prompt"),
                run_dir=run_dir,
                global_backtrack=bool(
                    planner_settings.get("global_backtrack", True)
                ),
                global_backtrack_path=planner_settings.get(
                    "global_backtrack_path"
                ),
                required_metric_kind=(
                    getattr(_optimization_metric(components), "kind", None)
                ),
                required_metric_weight=(
                    getattr(_optimization_metric(components), "weight", None)
                ),
                n_workers=planner_settings.get("n_workers"),
                n_per_worker=planner_settings.get("n_per_worker"),
                force_escape_budget=force_escape_n > 0 or plan_escape.reason == "rsi",
            )
            fingerprint = getattr(components.selector, "fingerprinter", None)
            qed_plan_followup = (
                fingerprint is not None and not campaign_adjustment
                and _qed_plateau_active(planner_settings, plan_rsi)
            )
            potency_action = (
                qed_plan_followup and _optimization_metric(components).kind == "f2_qed_pen"
            )
            if qed_plan_followup:
                attempts = store.attempts()
                dock_limit = planner_settings.get("qed_followup_max_docks_without_gain", 0)
                retired, dock_effort = _qed_parent_retirement(run_dir, rid, attempts, dock_limit)
            if config.target.upper() == "F2" and rid > 1:
                from .f2_planner_feedback import measured_f2_feedback, measured_potency_parents

                feedback_path = directory / "planning" / "f2_feedback.json"
                recorded_request = directory / "planning" / "attempt_01" / "request.json"
                if feedback_path.is_file():
                    f2_feedback = json.loads(feedback_path.read_text(encoding="utf-8"))
                elif not recorded_request.is_file():
                    f2_feedback = measured_f2_feedback(run_dir, rid)
                    if potency_action:
                        f2_feedback["measured_potency_parents"] = measured_potency_parents(
                            attempts, retired=retired, rid=rid, best=plan_best,
                            metric=_optimization_metric(components), fingerprinter=fingerprint,
                        )
                        if planner_settings.get("qed_plateau_near_hit_trial"):
                            near_hit = _qed_near_hit_trial(
                                prev_dir, rid, attempts, plan_best, _optimization_metric(components),
                                fingerprint, retired=retired,
                            )
                            if near_hit:
                                f2_feedback["near_hit_trial"] = near_hit
                                f2_feedback["measured_potency_parents"].insert(0, near_hit)
                    write_json(feedback_path, f2_feedback)
                else:
                    # A round started by an older runner must replay the original Planner prompt.
                    f2_feedback = {}
                require_potency_decision = potency_action and bool(f2_feedback.get("measured_potency_parents"))
                if require_potency_decision and recorded_request.is_file():
                    require_potency_decision = "F2 potency decision contract" in recorded_request.read_text(encoding="utf-8")
                request = request.model_copy(update={
                    "f2_feedback": f2_feedback or None,
                    "qed_potency_action_enabled": potency_action and bool(f2_feedback),
                    "qed_potency_decision_required": require_potency_decision,
                })
            # Soft Designer avoid_smarts: mirror hard QED-pen bans so explore sees them.
            if str(planner_settings.get("display_score") or "") == "f2_qed_pen":
                from strategy_planner.chemotype_bans import resolve_hard_ban_smarts

                ban_smarts = resolve_hard_ban_smarts(planner_settings)
                if ban_smarts:
                    merged = list(
                        dict.fromkeys(
                            list(request.digest.avoid_smarts or []) + ban_smarts
                        )
                    )
                    request = request.model_copy(
                        update={
                            "digest": request.digest.model_copy(
                                update={"avoid_smarts": merged}
                            )
                        }
                    )

            # Optional, bounded history from this run's ExperimentStore.
            # Disabled by default; Round 1 and empty histories are unchanged.
            # Failures must not interrupt the round — continue without memory.
            if planner_settings.get("use_experiment_memory", False):
                try:
                    from experiment_memory.planner_integration import (
                        attach_memory_to_planner_request,
                    )

                    request = attach_memory_to_planner_request(
                        request,
                        store,
                        before_round=config.round_id,
                        enabled=True,
                        run_dir=run_dir,
                    )
                except Exception as exc:
                    _notify(
                        progress,
                        f"Experiment memory skipped ({type(exc).__name__}); "
                        "continuing without it.",
                    )

            # Pre-plan: basin reseed shortlist for explore parents only.
            # Enum/BRICS/other generators run post-plan from tool_budgets.
            picks = None
            reseed_artifact = None
            on_plateau = False
            elite_smiles: list[str] = []
            elite_scores: dict[str, float] = {}
            # Live docked run-best from elites.json only (not ChemProp chain scores).
            archive_champion_smiles: str | None = None
            since = 0
            if config.round_id > 1 and prev_dir:
                analysis_path = prev_dir / "docking_analysis.json"
                elites_path = prev_dir / "elites.json"
                if analysis_path.is_file() and elites_path.is_file():
                    try:
                        analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
                        elites_payload = json.loads(elites_path.read_text(encoding="utf-8"))
                        since = int(
                            (analysis.get("improvement") or {}).get(
                                "rounds_since_improvement"
                            )
                            or 0
                        )
                        best_archive: tuple[float, str] | None = None
                        for m in elites_payload.get("members") or []:
                            if not isinstance(m, dict) or not m.get("smiles"):
                                continue
                            smi = m["smiles"]
                            elite_smiles.append(smi)
                            try:
                                sc = float(m.get("score"))
                            except (TypeError, ValueError):
                                continue
                            elite_scores[smi] = sc
                            if best_archive is None or sc < best_archive[0]:
                                best_archive = (sc, smi)
                        if best_archive is not None:
                            archive_champion_smiles = best_archive[1]
                        on_plateau = should_plateau_reseed(since, enabled=True)
                    except Exception as exc:
                        _notify(
                            progress,
                            f"Plateau gate skipped ({type(exc).__name__}); continuing.",
                        )

            from strategy_planner.tool_plan import (
                ToolBudget,
                planned_n,
                tool_caps_from_settings,
            )

            tool_caps = tool_caps_from_settings(
                planner_settings,
                max_proposals=config.max_proposals,
                on_plateau=on_plateau,
            )

            # Reseed shortlist when plateau + enabled (n refined after plan if budgets say 0).
            if (
                planner_settings.get("plateau_reseed", True)
                and on_plateau
                and config.round_id > 1
            ):
                try:
                    starter_smiles = [
                        s.get("canonical_smiles") or s.get("smiles")
                        for s in seeds
                        if isinstance(s, dict)
                    ]
                    exclude = collect_prior_reseed_smiles(
                        run_dir, before_round_id=config.round_id
                    ) + [s for s in starter_smiles if s]
                    max_sim = float(
                        planner_settings.get("plateau_reseed_max_similarity", 0.50)
                    )
                    cluster_basin = bool(
                        planner_settings.get("cluster_basin_reseed", True)
                    )
                    exclude_clusters = (
                        leader_cluster_ids(
                            elite_smiles,
                            cluster_split_path=planner_settings.get(
                                "cluster_split_path"
                            ),
                        )
                        if cluster_basin
                        else []
                    )
                    n_reseed = int(
                        planner_settings.get("plateau_reseed_n")
                        or default_plateau_shortlist_size()
                    )
                    picks = build_plateau_reseed_picks(
                        run_dir=run_dir,
                        dataset_path=planner_settings.get("dockstring_dataset_path"),
                        target=config.target,
                        elite_smiles=elite_smiles,
                        exclude_smiles=exclude,
                        round_index=request.round_index,
                        n_candidates=n_reseed,
                        max_similarity=max_sim,
                        basin_index_path=planner_settings.get("basin_index_path"),
                        cluster_split_path=planner_settings.get("cluster_split_path"),
                        one_per_cluster=cluster_basin,
                        exclude_cluster_ids=exclude_clusters or None,
                        backtrack_enabled=bool(
                            planner_settings.get("backtrack_archive", True)
                        ),
                        backtrack_prefer=bool(
                            planner_settings.get("backtrack_prefer_on_plateau", True)
                        ),
                        backtrack_max_similarity=float(
                            planner_settings.get(
                                "backtrack_max_similarity", max_sim
                            )
                        ),
                        backtrack_max_fraction=_effective_backtrack_max_fraction(
                            planner_settings, prev_dir
                        ),
                        qed_floor=planner_settings.get("reseed_qed_floor"),
                        qed_pen_weight=planner_settings.get("reseed_qed_pen_weight"),
                    )
                    reseed_artifact = picks_to_artifact(
                        picks, rounds_since_improvement=since
                    )
                except Exception as exc:
                    picks = None
                    reseed_artifact = failed_reseed_artifact(
                        rounds_since_improvement=since,
                        error_type=type(exc).__name__,
                    )
                    _notify(
                        progress,
                        f"Basin reseed skipped ({type(exc).__name__}); continuing.",
                    )

            seed_smiles: list[str] = []
            for s in seeds:
                if not isinstance(s, dict):
                    continue
                smi = s.get("canonical_smiles") or s.get("smiles")
                if not isinstance(smi, str) or not smi.strip():
                    continue
                seed_smiles.append(smi)
                if smi not in elite_scores:
                    # Prefer optimization-metric units (objective_score / known seeds).
                    known = getattr(components.generator, "known_seed_scores", None) or {}
                    raw = (
                        s.get("objective_score")
                        if s.get("objective_score") is not None
                        else known.get(smi, s.get("score"))
                    )
                    try:
                        elite_scores[smi] = float(raw)
                    except (TypeError, ValueError):
                        pass

            from .planner_calls import RecordedPlannerClient

            client = RecordedPlannerClient(
                directory / "planning", client=getattr(components.generator, "client", None),
                env_file=getattr(components.generator, "env_file", None),
                api_key_env=getattr(components.generator, "api_key_env", "NRP_LLM_API_KEY"),
                max_attempts=int(planner_settings.get("max_attempts", 2)),
            )
            rules_only = rid <= int(control.get("rules_only_through_round") or 0)
            if rules_only:
                _notify(progress, "Supervisor: using the deterministic planner for this round.", kind="planning")
            try:
                response = plan_round(
                    request,
                    client=client,
                    model=planner_settings.get("model", signature.get("model", "qwen3-small")),
                    reasoning_effort=planner_settings.get("reasoning_effort", "low"),
                    enable_thinking=bool(planner_settings.get("enable_thinking", False)),
                    max_attempts=int(planner_settings.get("max_attempts", 2)),
                    use_llm=bool(planner_settings.get("use_llm", True)) and not rules_only,
                    dockstring_seed_picks=picks,
                    run_dir=run_dir,
                    tool_caps=tool_caps,
                )
            finally:
                write_json(directory / "planning" / "usage.json", client.usage())
            scaffold_exploration = (
                planner_settings.get("display_score") == "f2_qed_pen"
                and plan_rsi >= int(planner_settings.get("qed_polish_rounds") or 6)
            )
            if scaffold_exploration or campaign_adjustment == "qed_scout":
                from strategy_planner.enforce import ensure_plateau_explore_floor

                response = ensure_plateau_explore_floor(
                    request, response,
                    floor=6 if campaign_adjustment == "qed_scout" else 4,
                    preserve_incubate=campaign_adjustment != "qed_scout",
                )
            if campaign_adjustment == "qed_scout":
                scout_note = (
                    " Explore distinct under-tested scaffold families. Target QED 0.80 "
                    "or higher while retaining competitive F2 docking."
                )
                response = response.model_copy(update={"workers": [
                    worker.model_copy(update={"instruction": (worker.instruction or "") + scout_note})
                    if worker.mode == "explore" else worker
                    for worker in response.workers
                ]})
            payload = response.model_dump(mode="json")
            payload["meta"]["usage"] = client.usage()
            if campaign_adjustment:
                payload["meta"]["campaign_adjustment"] = campaign_adjustment

            # Post-plan: execute tool_budgets (enum, BRICS, replace, MMP, …).
            strategy = (payload.get("meta") or {}).get("strategy_decision") or {}
            raw_budgets = strategy.get("tool_budgets") or []
            budgets: list[ToolBudget] = []
            for raw in raw_budgets:
                try:
                    budgets.append(ToolBudget.model_validate(raw))
                except Exception:
                    continue

            retired_parent_smiles = set()
            potency_ids = set()
            if qed_plan_followup:
                near_hit = (request.f2_feedback or {}).get("near_hit_trial")
                near_hit_ids = {near_hit["candidate_id"]} if near_hit else set()
                retired_parent_smiles = {
                    row["canonical_smiles"] for row in attempts
                    if row["candidate_id"] in retired and row.get("canonical_smiles")
                }
                soft = payload["meta"].get("soft_knob_proposal") or {}
                requested_ids = soft.get("potency_focus_parent_ids") or []
                measured_board = {
                    parent["candidate_id"]: parent
                    for parent in (request.f2_feedback or {}).get("measured_potency_parents", [])
                }
                preferred = [
                    measured_board[cid] for cid in requested_ids[:2]
                    if request.qed_potency_action_enabled and cid in measured_board
                ]
                parents, tracked = _qed_plateau_parents(
                    run_dir, rid, attempts, plan_best, _optimization_metric(components), fingerprint,
                    retired=set(retired) | near_hit_ids, preferred=preferred,
                )
                if request.qed_potency_decision_required:
                    action = soft.get("potency_action") or {"decision": "missing"}
                    tried = _qed_potency_fallback_history(run_dir, rid)
                    fallback = _qed_potency_fallback(
                        action, parents, measured_board, retired=set(retired) | near_hit_ids, tried=tried,
                    )
                    if fallback is not None and planner_settings.get("use_llm", True) and not rules_only:
                        parents = [fallback]
                        preferred = [fallback]
                        tried.add(fallback["candidate_id"])
                        payload["meta"]["qed_potency_fallback_parent_id"] = fallback["candidate_id"]
                    payload["meta"]["qed_potency_decision"] = action
                    payload["meta"]["qed_potency_fallback_tried_ids"] = sorted(tried)
                potency_ids = {parent["candidate_id"] for parent in preferred} & {
                    parent["candidate_id"] for parent in parents
                }
                if potency_ids:
                    payload["meta"]["applied_potency_focus_parent_ids"] = sorted(potency_ids)
                payload["meta"]["qed_plateau_parents"] = parents
                payload["meta"]["qed_plateau_tracked_families"] = tracked
                payload["meta"]["qed_plateau_retired_parents"] = retired
                if dock_limit:
                    payload["meta"]["qed_plateau_docks_since_parent_gain"] = dock_effort
                if near_hit:
                    payload["meta"]["qed_plateau_near_hit_trial"] = near_hit
                generation_parents = ([near_hit] if near_hit else []) + parents
                if generation_parents:
                    existing = next((item for item in budgets if item.name == "enum_edits"), None)
                    args = dict(existing.args) if existing else {}
                    args["qed_plateau_measured_focus"] = [parent["smiles"] for parent in generation_parents]
                    budgets = [item for item in budgets if item.name != "enum_edits"] + [
                        ToolBudget(name="enum_edits", n=max(8, existing.n if existing else 0), args=args)
                    ]
                    local_workers = [worker for worker in payload["workers"] if worker["mode"] == "local"]
                    for worker, parent in zip(local_workers, generation_parents):
                        worker.update(
                            seed_id=parent["candidate_id"], smiles=parent["smiles"],
                            dock=None, chemprop=None, keep_smarts=[], sim_to_parent=[0.4, 0.9],
                            instruction=(
                                f"Follow up this measured QED-pen parent ({parent['score']:.3f}). "
                                "Preserve its scaffold and try distinct edits that improve the "
                                "combined docking and QED score. Specify all stereocenters."
                            ),
                        )
                        if parent is near_hit:
                            worker["instruction"] += (
                                f" Raw F2 was {parent['raw_f2']:.2f} and QED was {parent['qed']:.3f}. "
                                f"At the same raw score, QED above {parent['required_qed_at_same_raw']:.4f} "
                                "would beat the incumbent. Seek QED gains while retaining raw docking strength."
                            )
                        elif parent["candidate_id"] in potency_ids:
                            evidence = measured_board[parent["candidate_id"]]
                            worker["instruction"] += (
                                f" The parent measured raw F2 {evidence['raw_f2']:.2f} and QED {evidence['qed']:.3f}. "
                                "Test edits aimed at improving raw docking while retaining QED."
                            )
                if retired:
                    workers = payload["workers"]
                    for worker in workers:
                        if worker.get("seed_id") in retired or worker.get("smiles") in retired_parent_smiles:
                            worker.update(
                                mode="explore", seed_id=None, smiles=None, dock=None, chemprop=None,
                                keep_smarts=[], sim_to_parent=None,
                                instruction="Explore a different scaffold. Propose novel molecules with competitive docking and QED.",
                            )
                    if payload.get("round_spec"):
                        mix = Counter(worker["mode"] for worker in workers)
                        payload["round_spec"]["mix"] = {mode: mix[mode] for mode in ("local", "diverse", "explore")}

            if (control.get("underlimit_followup") and prev_dir is not None and fingerprint is not None
                    and plan_rsi >= 5):
                earlier_attempts = [attempt for attempt in store.attempts() if attempt["round_id"] < rid]
                raw_trial = _qed_near_hit_trial(
                    prev_dir, rid, earlier_attempts, plan_best, _optimization_metric(components),
                    fingerprint, retired=(), raw_f2=True,
                )
                measured = _underlimit_measured_parents(earlier_attempts)
                strongest = sorted(measured, key=lambda cid: (measured[cid][0], -measured[cid][1], cid))
                smiles_by_id = {
                    row["candidate_id"]: row["canonical_smiles"] for row in earlier_attempts
                    if row.get("canonical_smiles")
                }
                focus = [
                    smiles_by_id[cid] for cid in strongest[:3]
                    if cid in smiles_by_id and measured[cid][0] <= measured[strongest[0]][0] + 0.5
                ] if _underlimit_enum_block(plan_rsi) else []
                if raw_trial:
                    payload["meta"]["raw_f2_near_hit_trial"] = raw_trial
                    focus = list(dict.fromkeys([raw_trial["smiles"], *focus]))[:3]
                    worker = next((w for w in payload["workers"] if w["mode"] == "local"), None)
                    if worker is not None:
                        worker.update(
                            seed_id=raw_trial["candidate_id"], smiles=raw_trial["smiles"],
                            dock=raw_trial["raw_f2"], chemprop=None, keep_smarts=[], sim_to_parent=[0.4, 0.9],
                            instruction=(f"Follow up this measured F2 parent ({raw_trial['raw_f2']:.2f}). "
                                         "Try distinct scaffold-preserving edits to improve raw docking. "
                                         "Specify all stereocenters."),
                        )
                if focus:
                    existing = next((budget for budget in budgets if budget.name == "enum_edits"), None)
                    args = dict(existing.args) if existing else {}
                    args["underlimit_measured_focus"] = focus
                    budgets = [budget for budget in budgets if budget.name != "enum_edits"] + [
                        ToolBudget(name="enum_edits", n=max(2 * len(focus), existing.n if existing else 0), args=args)
                    ]
                    payload["meta"]["underlimit_enum_parents"] = focus

            from strategy_planner.niche_slots import load_niche_slots
            from strategy_planner.tool_executor import execute_tool_budgets

            niche_path = prev_dir / "niche_slots.json" if prev_dir else None
            niche_state = load_niche_slots(niche_path) if niche_path else None
            niche_smiles = (
                [s.smiles for s in niche_state.slots] if niche_state is not None else []
            )
            shortlist_smiles = (
                [p.smiles for p in picks.all_picks()] if picks is not None else []
            )
            cluster_by_smiles: dict = {}
            if picks is not None:
                for p in picks.all_picks():
                    if p.cluster is not None:
                        cluster_by_smiles[p.smiles] = p.cluster

            used_roots = _load_enum_roots_used(run_dir)
            new_docks = _prev_round_dock_smiles(prev_dir)
            prefer_parents = _prefer_enum_parents(
                elite_smiles=elite_smiles,
                seed_smiles=seed_smiles,
                new_docks=new_docks,
                used_roots=used_roots,
            )
            if not prefer_parents and not used_roots:
                prefer_parents = list(dict.fromkeys(list(elite_smiles) + seed_smiles))
            # High-RSI pivot: do not force the fortress champion into enum/rxn parents.
            try:
                deepen_max_tools = int(
                    planner_settings.get(
                        "plateau_deepen_max_rsi",
                        max(12, int(planner_settings.get("champion_stall_escape_rsi", 8) or 8)),
                    )
                    or 12
                )
            except (TypeError, ValueError):
                deepen_max_tools = 12
            polish_r_tools = 6
            try:
                polish_r_tools = int(planner_settings.get("qed_polish_rounds", 6) or 6)
            except (TypeError, ValueError):
                polish_r_tools = 6
            deepen_max_tools = max(polish_r_tools + 1, deepen_max_tools)
            ban_champ_tools = (
                str(planner_settings.get("display_score") or "") == "f2_qed_pen"
                and int(since or 0) >= deepen_max_tools
            )
            # Always keep the live archive run-best in prefer even if previously "used"
            # — unless high-RSI leader ban is active.
            if archive_champion_smiles and not ban_champ_tools:
                prefer_parents = list(
                    dict.fromkeys([archive_champion_smiles] + list(prefer_parents))
                )
            # Merge MCTS/tool-budget enum prefer_parents into the runtime prefer list.
            for raw_b in budgets:
                try:
                    bname = getattr(raw_b, "name", None) or (
                        raw_b.get("name") if isinstance(raw_b, dict) else None
                    )
                    if bname != "enum_edits":
                        continue
                    bargs = getattr(raw_b, "args", None)
                    if bargs is None and isinstance(raw_b, dict):
                        bargs = raw_b.get("args") or {}
                    mcts_pref = list((bargs or {}).get("prefer_parents") or [])
                    prefer_parents = list(
                        dict.fromkeys(
                            [p for p in mcts_pref if isinstance(p, str) and p.strip()]
                            + list(prefer_parents)
                        )
                    )
                except Exception:
                    continue
            exclude_smiles = _known_smiles_for_enum(run_dir, store)

            # Iterate off prior tool productions: winners → prefer/chain parents;
            # undocked ChemProp leftovers → carryover re-queue; hit counts → budget boost.
            from strategy_planner.tool_lineage import boost_tool_budgets, load_tool_lineage

            lineage = load_tool_lineage(
                prev_dir,
                dock_ceiling=float(
                    planner_settings.get("tool_lineage_dock_ceiling", -13.5)
                ),
                max_parents=int(planner_settings.get("tool_lineage_max_parents", 12)),
                max_carryover=int(
                    planner_settings.get("tool_lineage_max_carryover", 16)
                ),
            )
            if lineage.prefer_parents:
                prefer_parents = list(
                    dict.fromkeys(list(lineage.prefer_parents) + list(prefer_parents))
                )
            if ban_champ_tools and archive_champion_smiles:
                from strategy_planner.parent_board import strip_banned_scaffold_parents

                prefer_parents, _ = strip_banned_scaffold_parents(
                    prefer_parents,
                    ban_keys=None,
                    champ_smiles=archive_champion_smiles,
                )
            if lineage.dock_hit_counts:
                mcts_pol = _mcts_policy_from_strategy(strategy)
                # Escape/reseed: do not let BRICS dock-hit lineage undo hard n caps.
                skip_boost = (
                    _ESCAPE_NO_BOOST_TOOLS
                    if mcts_pol in {"escape", "reseed"}
                    else None
                )
                budgets = boost_tool_budgets(
                    budgets,
                    lineage.dock_hit_counts,
                    tool_caps,
                    skip_tools=skip_boost,
                )
                strategy = dict(strategy or {})
                strategy["tool_budgets"] = [b.model_dump(mode="json") for b in budgets]
                payload.setdefault("meta", {})["strategy_decision"] = strategy
                skip_note = (
                    f" (skipped boost for {','.join(sorted(skip_boost))})"
                    if skip_boost
                    else ""
                )
                _notify(
                    progress,
                    "Tool lineage: boost budgets from prior docks "
                    + ",".join(
                        f"{k}={v}"
                        for k, v in sorted(lineage.dock_hit_counts.items())
                    )
                    + skip_note,
                )
            if lineage.prefer_parents or lineage.carryover_proposals:
                _notify(
                    progress,
                    f"Tool lineage: chain {len(lineage.prefer_parents)} prior "
                    f"tool winners; carryover {len(lineage.carryover_proposals)}.",
                )

            # Sticky near-hits (incubate) + Murcko RSI×effort for Pareto/decay gate.
            sticky_parents: list[str] = []
            murcko_stats: dict[str, dict[str, int]] = {}
            try:
                from strategy_planner.incubate_parents import (
                    INCUBATE_STATE_FILE,
                    load_incubate_state,
                    murcko_lineage_stats_lookup,
                )

                incubate_state = load_incubate_state(run_dir / INCUBATE_STATE_FILE)
                for member in incubate_state.get("members") or []:
                    if not isinstance(member, dict):
                        continue
                    smi = member.get("smiles")
                    if not isinstance(smi, str) or not smi:
                        continue
                    sticky_parents.append(smi)
                    if smi not in elite_scores and member.get("dock") is not None:
                        try:
                            elite_scores[smi] = float(member["dock"])
                        except (TypeError, ValueError):
                            pass
                # Keep incubates in the tool parent pool even when elites.json is empty.
                if sticky_parents:
                    elite_smiles = list(
                        dict.fromkeys(list(sticky_parents) + list(elite_smiles))
                    )
                lineage_path = (
                    prev_dir / "lineage_summary.json" if prev_dir is not None else None
                )
                if lineage_path is not None and lineage_path.is_file():
                    import json as _json

                    murcko_stats = murcko_lineage_stats_lookup(
                        _json.loads(lineage_path.read_text(encoding="utf-8")),
                        effort_metric=str(
                            planner_settings.get("lineage_effort_metric", "n_docked")
                            or "n_docked"
                        ),
                    )
            except Exception as exc:
                _notify(
                    progress,
                    f"Tool parent RSI/sticky skipped ({type(exc).__name__}); "
                    "continuing ungated sticky.",
                )

            # If plan allocated reseed n=0, drop shortlist inject (keep artifact for audit).
            if planned_n(budgets, "pick_dockstring_seeds") <= 0 and picks is not None:
                # Still keep artifact; explore parents already assigned during plan.
                pass

            champion_family = _peak_family_parents(
                prev_dir,
                archive_champion_smiles,
                n=4,
            )
            # Ensure family near-hits carry live dock scores into the parent gate.
            if prev_dir is not None and champion_family:
                try:
                    da_path = prev_dir / "docking_analysis.json"
                    if da_path.is_file():
                        da = json.loads(da_path.read_text(encoding="utf-8"))
                        by_smi = {
                            row["smiles"]: float(row["score"])
                            for row in (da.get("ranking") or [])
                            if isinstance(row, dict)
                            and isinstance(row.get("smiles"), str)
                            and row.get("score") is not None
                        }
                        for smi in champion_family:
                            if smi not in elite_scores and smi in by_smi:
                                elite_scores[smi] = by_smi[smi]
                except (OSError, json.JSONDecodeError, TypeError, ValueError):
                    pass
            if champion_family and not ban_champ_tools:
                elite_smiles = list(
                    dict.fromkeys(list(elite_smiles) + champion_family)
                )
                prefer_parents = list(
                    dict.fromkeys(
                        ([archive_champion_smiles] if archive_champion_smiles else [])
                        + champion_family
                        + list(prefer_parents)
                    )
                )
            from docking_selection.selector import PortfolioSelector

            def hop_rejection_reason(smiles: str) -> str | None:
                try:
                    screened = components.chemistry.screen(smiles)
                except ValueError:
                    return "invalid_smiles"
                if not screened["eligible"]:
                    return next(iter(screened.get("reasons") or []), "chemistry_filter")
                selector = components.selector
                if (
                    isinstance(selector, PortfolioSelector)
                    and selector.config.exclude_reference_members
                    and selector.reference is not None
                    and screened["canonical_smiles"] in selector.reference
                ):
                    return "reference_member"
                return None

            def available_tool_parents(smiles):
                return [smi for smi in (smiles or []) if smi not in retired_parent_smiles]

            if retired_parent_smiles:
                for budget in budgets:
                    if budget.name == "enum_edits":
                        for key in ("prefer_parents", "focus_parents"):
                            if key in budget.args:
                                budget.args[key] = available_tool_parents(budget.args[key])

            tool_exec = execute_tool_budgets(
                budgets,
                elite_smiles=available_tool_parents(elite_smiles),
                elite_scores=elite_scores,
                niche_smiles=available_tool_parents(niche_smiles),
                seed_smiles=available_tool_parents(seed_smiles),
                prefer_parents=available_tool_parents(prefer_parents) or None,
                chain_parents=available_tool_parents(lineage.prefer_parents) or None,
                chain_scores=lineage.parent_scores or None,
                sticky_parents=available_tool_parents(sticky_parents) or None,
                murcko_stats=murcko_stats or None,
                exclude_smiles=list(dict.fromkeys([*(exclude_smiles or []), *sorted(retired_parent_smiles)])) or None,
                shortlist_smiles=available_tool_parents(shortlist_smiles),
                cluster_by_smiles=cluster_by_smiles or None,
                chemistry_limits=dict(components.chemistry.limits),
                planner_settings=planner_settings,
                run_dir=run_dir,
                target=config.target,
                round_index=request.round_index,
                champion_smiles=archive_champion_smiles if archive_champion_smiles not in retired_parent_smiles else None,
                champion_family_smiles=available_tool_parents(champion_family) or None,
                ban_champion_parents=ban_champ_tools,
                scaffold_hop_rejection_reason=(
                    hop_rejection_reason if planner_settings.get("display_score") == "f2_qed_pen" else None
                ),
            )
            if (
                planner_settings.get("qed_graphga_escape") and fingerprint is not None and plan_best is not None
                and not campaign_adjustment and _qed_plateau_active(planner_settings, plan_rsi)
            ):
                from strategy_planner.graphga_escape import graphga_escape

                metric = _optimization_metric(components)
                ranked = []
                for attempt in attempts:
                    if (attempt["round_id"] >= rid or attempt.get("status") != "completed"
                            or attempt.get("is_synthetic")):
                        continue
                    score = (attempt.get("measurement") or {}).get("score")
                    smiles = attempt.get("canonical_smiles")
                    if score is not None and smiles and score <= plan_best + 2.0 and smiles not in retired_parent_smiles:
                        ranked.append((metric.from_docking(score, smiles=smiles), smiles))
                graph_parents = {}
                for score, smiles in sorted(ranked):
                    if score > plan_best + 2.0:
                        break
                    key = fingerprint.scaffold(smiles, generic=True)
                    if key:
                        graph_parents.setdefault(key, smiles)
                    if len(graph_parents) == 6:
                        break
                graph_artifact = graphga_escape(
                    list(graph_parents.values()), fingerprint=fingerprint,
                    screen=components.chemistry.screen, exclude=exclude_smiles or (),
                    seed=config.seed + rid,
                )
                tool_exec.artifacts["graphga_escape"] = graph_artifact
                tool_exec.children[:0] = [("graphga_escape", child) for child in graph_artifact["children"]]
                tool_exec.tool_calls.append({
                    "name": "graphga_escape", "status": graph_artifact["status"],
                    "n": len(graph_artifact["children"]), "arguments": graph_artifact["arguments"],
                })
            if scaffold_exploration:
                hop_artifact = tool_exec.artifacts.get("scaffold_hop_retrieve") or {}
                redesign_parent = None
                if potency_action and planner_settings.get("qed_scaffold_redesign"):
                    redesign_parent = _measured_scaffold_redesign_parent(
                        attempts, rid, plan_best, _optimization_metric(components), fingerprint, retired=retired,
                    )
                _assign_scaffold_workers(payload, hop_artifact.get("parents") or [], redesign_parent=redesign_parent)
            elif control.get("underlimit_followup") and prev_dir is not None and plan_rsi >= 5:
                previous_path = prev_dir / "docking_analysis.json"
                previous = json.loads(previous_path.read_text(encoding="utf-8")) if previous_path.is_file() else {}
                allocation = (previous.get("selection") or {}).get("batch_allocation") or {}
                explorer = next((worker for worker in payload["workers"] if worker["mode"] == "explore"), None)
                if allocation.get("unfilled", 0) >= 2 and explorer is not None and not payload.get("stop"):
                    explorer.update(
                        seed_id=None, smiles=None, dock=None, chemprop=None, keep_smarts=[], sim_to_parent=None,
                        instruction=("Design new ring scaffolds from scratch for stronger raw F2 docking. "
                                     "Use distinct ring connectivity across proposals and follow the chemistry "
                                     "and stereochemistry limits."),
                    )
                    payload["meta"]["scaffold_worker_routes"] = {explorer["worker_id"]: "de_novo_scaffold"}
            if request.qed_potency_action_enabled and payload["meta"].get("soft_knob_proposal") and not payload.get("stop"):
                from .final_worker_instructions import finalize_worker_instructions

                handoff_dir = directory / "planning" / "final_workers"
                handoff_client = RecordedPlannerClient(
                    handoff_dir, client=client.client, env_file=client.env_file,
                    api_key_env=client.api_key_env, max_attempts=1, max_output_tokens=1600,
                )
                try:
                    applied = finalize_worker_instructions(
                        payload["workers"], feedback=request.f2_feedback or {},
                        potency_ids=potency_ids, client=handoff_client,
                        model=planner_settings.get("model", signature.get("model", "qwen3-small")),
                    )
                    payload["meta"]["final_worker_handoff"] = {"applied": applied}
                except Exception as exc:
                    payload["meta"]["final_worker_handoff"] = {"error_type": type(exc).__name__}
                finally:
                    write_json(handoff_dir / "usage.json", handoff_client.usage())
            # Prepend ChemProp leftovers so they compete again before new spray.
            if lineage.carryover_proposals:
                carry_children = [
                    ("tool_carryover", c) for c in lineage.carryover_proposals
                ]
                tool_exec.children = carry_children + list(tool_exec.children)
            payload["_tool_lineage"] = lineage.to_artifact()

            enum_artifact = tool_exec.artifacts.get("enum_edits")
            crossover_artifact = tool_exec.artifacts.get("brics_crossover")
            if enum_artifact:
                # Only burn roots that actually emitted children (not all prefers).
                used_now = {
                    c.get("parent")
                    for c in (enum_artifact.get("children") or [])
                    if isinstance(c, dict) and isinstance(c.get("parent"), str)
                }
                if used_now:
                    _save_enum_roots_used(run_dir, used_roots | used_now)
                n_kids = len(enum_artifact.get("children") or [])
                n_champ = (enum_artifact.get("arguments") or {}).get(
                    "n_champion_grow_picked"
                )
                _notify(
                    progress,
                    f"Enum edits: {n_kids} novel children "
                    f"(prefer {len(prefer_parents)} parents; "
                    f"champion_grow={n_champ}; "
                    f"exclude {len(exclude_smiles)} known).",
                )

            tool_calls = [
                t
                for t in list((payload.get("meta") or {}).get("tool_calls") or [])
                if isinstance(t, dict)
                and t.get("name")
                not in {
                    "pick_dockstring_seeds",
                    "brics_crossover",
                    "enum_edits",
                    "brics_replace",
                    "mmp_edits",
                    "scaffold_hop_retrieve",
                    "rxn_explore",
                    "ga_mutate",
                    "selfies_mutate",
                    "aza_scan",
                    "halo_migrate",
                    "ring_contract",
                    "pose_filter",
                }
            ]
            if reseed_artifact is not None:
                tool_calls.append({
                    "name": reseed_artifact.get("tool"),
                    "status": reseed_artifact.get("status"),
                    "error_type": reseed_artifact.get("error_type"),
                    "n": reseed_artifact.get("n"),
                    "arguments": reseed_artifact.get("arguments"),
                })
            tool_calls.extend(tool_exec.tool_calls)
            payload.setdefault("meta", {})["tool_calls"] = tool_calls
            payload["_planner_request"] = request.model_dump(mode="json")
            payload["_critic_feedback"] = feedback
            if reseed_artifact is not None:
                payload["_plateau_reseed_artifact"] = reseed_artifact
            payload["_tool_exec_artifacts"] = tool_exec.artifacts
            payload["_tool_exec_children"] = tool_exec.children
            payload["_pose_filter_plan"] = tool_exec.pose_filter
            if crossover_artifact is not None:
                payload["_crossover_artifact"] = crossover_artifact
            if enum_artifact is not None:
                payload["_enum_artifact"] = enum_artifact
            return payload

        plan_payload = stage(
            "planning",
            _plan,
            label="[0/5] Strategy planning",
            detail=f"NRP planner · {planner_settings.get('model', signature.get('model'))}",
        )
        reseed_artifact = plan_payload.pop("_plateau_reseed_artifact", None)
        crossover_artifact = plan_payload.pop("_crossover_artifact", None)
        enum_artifact = plan_payload.pop("_enum_artifact", None)
        tool_exec_artifacts = plan_payload.pop("_tool_exec_artifacts", None) or {}
        tool_exec_children = plan_payload.pop("_tool_exec_children", None) or []
        pose_filter_plan = plan_payload.pop("_pose_filter_plan", None)
        tool_lineage_artifact = plan_payload.pop("_tool_lineage", None)
        planner_request = plan_payload.pop("_planner_request", None)
        feedback = plan_payload.pop("_critic_feedback", None)
        if planner_request is not None:
            write_json(directory / "planner_request.json", planner_request)
        if feedback is not None:
            write_json(directory / "planner_feedback.json", feedback)
        # Append ProLIF Pose IFP text to local-worker instructions when enabled.
        pose_settings = _pose_reports_settings(components)
        if pose_settings.get("enabled") and plan_payload.get("workers"):
            try:
                from docking_selection.pose_report import inject_pose_reports_into_workers

                plan_payload["workers"] = inject_pose_reports_into_workers(
                    list(plan_payload["workers"]),
                    run_dir=run_dir,
                    chemistry_signature=components.chemistry.signature,
                    docking_signature=components.docker.signature,
                    settings=pose_settings,
                )
                meta = dict(plan_payload.get("meta") or {})
                meta["pose_reports_injected"] = True
                plan_payload["meta"] = meta
            except Exception:
                pass
        context["planner_response"] = plan_payload
        if plan_payload.get("round_spec"):
            planned_dock_k = plan_payload["round_spec"].get("dock_k")
        write_json(directory / "round_spec.json", plan_payload)

        niche_payload = (plan_payload.get("meta") or {}).get("niche_slots")
        if niche_payload is not None:
            from strategy_planner.niche_slots import write_niche_slots
            from strategy_planner.schemas import NicheSlotsState

            write_niche_slots(
                directory / "niche_slots.json",
                NicheSlotsState.model_validate(niche_payload),
            )

        strategy_decision = (plan_payload.get("meta") or {}).get("strategy_decision")
        if strategy_decision is not None:
            write_json(directory / "strategy_decision.json", strategy_decision)
            stance = strategy_decision.get("stance") or "n/a"
            focus = strategy_decision.get("focus_lineage_ids") or []
            focus_s = ",".join(str(f)[:24] for f in focus[:2]) or "—"
            _notify(
                progress,
                f"Strategy: {stance} focus=[{focus_s}] "
                f"({strategy_decision.get('source') or 'rules'}).",
                kind="strategy",
                stance=stance,
                source=strategy_decision.get("source"),
            )
            try:
                from experiment_memory.intervention_outcomes import (
                    goal_kpis,
                    open_intervention,
                )

                lineage = None
                trends = None
                if planner_request is not None:
                    lineage = planner_request.get("lineage_summary")
                    trends = planner_request.get("edit_trends")
                open_intervention(
                    run_dir,
                    round_id=config.round_id,
                    source="strategy_decision",
                    stance=strategy_decision.get("stance"),
                    rationale=strategy_decision.get("rationale"),
                    kpis=goal_kpis(lineage, trends),
                )
                # Plateau parent-board allocation journal (F outcomes closed next round).
                if bool(planner_settings.get("allocation_memory_enabled", False)):
                    from experiment_memory.allocation_journal import open_allocation

                    prefer = strategy_decision.get("tool_prefer_parents") or {}
                    if not isinstance(prefer, dict):
                        prefer = {}
                    run_best_f = None
                    if planner_request is not None:
                        digest = planner_request.get("digest") or {}
                        if isinstance(digest, dict):
                            run_best_f = digest.get("best_dock_so_far")
                        sc = planner_request.get("last_scorecard") or {}
                        if run_best_f is None and isinstance(sc, dict):
                            run_best_f = sc.get("best_dock")
                    focus_parents = list(
                        strategy_decision.get("focus_parents") or []
                    )
                    focus_seed_ids: list[str] = []
                    workers = plan_payload.get("workers") or []
                    if isinstance(workers, list) and focus_parents:
                        smi_to_seed: dict[str, str] = {}
                        for w in workers:
                            if not isinstance(w, dict):
                                continue
                            smi = w.get("smiles")
                            sid = w.get("seed_id")
                            if (
                                isinstance(smi, str)
                                and isinstance(sid, str)
                                and smi
                                and sid
                                and smi not in smi_to_seed
                            ):
                                smi_to_seed[smi] = sid
                        focus_seed_ids = [
                            smi_to_seed[s] for s in focus_parents if s in smi_to_seed
                        ]
                    open_allocation(
                        run_dir,
                        round_id=config.round_id,
                        focus_parents=focus_parents,
                        focus_seed_ids=focus_seed_ids,
                        niche_parents=list(strategy_decision.get("niche_keep") or []),
                        explore_parents=list(
                            strategy_decision.get("explore_parents") or []
                        ),
                        tool_prefer={
                            str(k): list(v)
                            for k, v in prefer.items()
                            if isinstance(v, list)
                        },
                        stance=strategy_decision.get("stance"),
                        run_best_f=(
                            float(run_best_f) if run_best_f is not None else None
                        ),
                        rationale=strategy_decision.get("rationale"),
                    )
            except Exception:
                pass

        if reseed_artifact is not None:
            write_json(directory / "plateau_reseed.json", reseed_artifact)
            n_parents = int(reseed_artifact.get("n") or 0)
            status = reseed_artifact.get("status") or "ok"
            if n_parents:
                _notify(
                    progress,
                    f"Plateau reseed tool: {n_parents} DOCKSTRING parents "
                    "for explore workers.",
                )
            elif status == "failed":
                _notify(
                    progress,
                    f"Plateau reseed failed ({reseed_artifact.get('error_type')}).",
                )

        if crossover_artifact is not None:
            write_json(directory / "brics_crossover.json", crossover_artifact)
            n_children = len(crossover_artifact.get("children") or [])
            if n_children:
                _notify(
                    progress,
                    f"BRICS crossover: {n_children} children queued for merge.",
                )

        if enum_artifact is not None:
            write_json(directory / "enum_edits.json", enum_artifact)
            n_enum = len(enum_artifact.get("children") or [])
            if n_enum:
                _notify(
                    progress,
                    f"Enum edits: {n_enum} children queued for merge.",
                )

        for tool_name, art in (tool_exec_artifacts or {}).items():
            if tool_name in {"enum_edits", "brics_crossover"}:
                continue
            if isinstance(art, dict):
                write_json(directory / f"{tool_name}.json", art)
                n_kids = len(art.get("children") or [])
                if n_kids:
                    _notify(
                        progress,
                        f"{tool_name}: {n_kids} children queued for merge.",
                    )

        if tool_lineage_artifact is not None:
            write_json(directory / "tool_lineage.json", tool_lineage_artifact)

    else:
        crossover_artifact = None
        enum_artifact = None
        tool_exec_artifacts = {}
        tool_exec_children = []
        pose_filter_plan = None
        tool_lineage_artifact = None

    generation_label = "[1/5] Generation"
    generation_detail = "generating proposals"
    if backend in {"nrp_chat_completions_v1", "team_molecular_designer_v1"}:
        generation_label += f" (NRP LLM: {signature['model']})"
        generation_detail = f"NRP LLM · {signature['model']}"
    elif backend == "fixed_proposals":
        generation_label += " (fixed proposals; no LLM)"
        generation_detail = "fixed proposals · no LLM"

    tool_parent_refs: list[dict] = []

    def _generate_with_crossover():
        if getattr(components.generator, "use_designer_memory", False) and context.get("planner_response"):
            from experiment_memory.designer_context import worker_lineages
            context["designer_lineages"] = worker_lineages(
                store.db, context["planner_response"]["workers"], before_round=rid,
                components={"docker": components.docker.signature, "predictor": components.predictor.signature},
            )
        generator = components.generator
        default_workers = getattr(generator, "max_workers", None)
        limited = default_workers is not None and rid <= int(
            control.get("reduced_workers_through_round") or 0
        )
        if limited:
            generator.max_workers = min(default_workers, 4)
            _notify(progress, f"Supervisor: limiting generation to {generator.max_workers} workers.", kind="generation")
        try:
            workdir = directory / "generation"
            generate = partial(_generate, generator, context, workdir, config.max_proposals, progress)
            if backend == "team_molecular_designer_v1" and context.get("planner_response"):
                from .nrp_generation_backoff import run_designer_with_backoff

                result = run_designer_with_backoff(
                    workdir, generate, notify=lambda message: _notify(progress, message, kind="generation"),
                )
            else:
                result = generate()
        finally:
            if limited:
                generator.max_workers = default_workers
        # Merge: on high-RSI / diversify, reserve seats for escape-hop tools so
        # designer+BRICS cannot squeeze scaffold_hop/rxn/selfies out of the cap.
        from strategy_planner.tool_executor import hypothesis_for

        try:
            scaffold_routes = ((plan_payload or {}).get("meta") or {}).get("scaffold_worker_routes") or {}
            if scaffold_routes:
                workers = plan_payload.get("workers") or []
                responses = result.get("designer_responses") or []
                by_smiles = {}
                for worker, response in zip(workers, responses):
                    route = scaffold_routes.get(worker["worker_id"])
                    for candidate in response.get("candidates") or []:
                        by_smiles.setdefault(candidate["smiles"], (route, worker.get("seed_id")))
                for proposal in result.get("proposals") or []:
                    route, parent_id = by_smiles.get(proposal["smiles"], (None, None))
                    if route:
                        proposal["hypothesis"] = f"{route}|{proposal.get('hypothesis') or ''}"
                    if route in {"scaffold_hop_parent", "scaffold_redesign"}:
                        proposal["parent_id"] = parent_id
                    if route == "scaffold_redesign":
                        proposal["generation_source"] = route
                        proposal["search_mode"] = "explore"
                redesign_parent = (plan_payload.get("meta") or {}).get("scaffold_redesign_parent")
                if redesign_parent:
                    proposals = result.get("proposals") or []
                    kept = _filter_scaffold_redesigns(proposals, redesign_parent, components.selector.fingerprinter)
                    result["proposals"] = kept
                    result["scaffold_redesign_rejected"] = len(proposals) - len(kept)
            tool_children = list(tool_exec_children or [])
            if not tool_children:
                # Backward-compatible fallback to enum/BRICS artifacts only.
                for child in list((enum_artifact or {}).get("children") or []):
                    if isinstance(child, dict):
                        tool_children.append(("enum_edits", child))
                for child in list((crossover_artifact or {}).get("children") or []):
                    if isinstance(child, dict):
                        tool_children.append(("brics_crossover", child))
            if not tool_children:
                return result

            strategy_meta = {}
            if isinstance(plan_payload, dict):
                strategy_meta = (plan_payload.get("meta") or {}).get(
                    "strategy_decision"
                ) or {}
            stance = (
                strategy_meta.get("stance")
                if isinstance(strategy_meta, dict)
                else None
            )
            try:
                deepen_max_merge = int(
                    planner_settings.get("plateau_deepen_max_rsi")
                    or planner_settings.get("champion_stall_escape_rsi")
                    or 12
                )
            except (TypeError, ValueError):
                deepen_max_merge = 12
            prioritize_escape = bool(
                planner_settings.get("escape_merge_priority", True)
            ) and (
                str(stance or "") == "diversify"
                or int(since or 0) >= max(0, deepen_max_merge)
            )
            try:
                escape_reserve = int(
                    planner_settings.get("escape_merge_reserve_slots", 24) or 24
                )
            except (TypeError, ValueError):
                escape_reserve = 24

            hop_children, other_tool_children = _partition_escape_priority_tools(
                tool_children
            )
            fingerprinter = getattr(components.selector, "fingerprinter", None)
            if scaffold_routes and fingerprinter is not None:
                scaffold_key = fingerprinter.scaffold
                incumbent = _archive_champion_smiles(
                    run_dir / f"round_{config.round_id - 1:03d}"
                )
                used_scaffolds = {scaffold_key(incumbent, generic=True)} if incumbent else set()
                scaffold_edits = []
                for item in tool_children:
                    tool, child = item
                    if tool not in {"brics_crossover", "brics_replace", "ring_contract", "selfies_mutate", "ga_mutate"}:
                        continue
                    try:
                        screened = components.chemistry.screen(child["smiles"])
                        key = scaffold_key(screened["canonical_smiles"], generic=True)
                        parent_keys = {
                            scaffold_key(parent, generic=True)
                            for parent in _tool_child_parent_smiles(child)
                        }
                    except (ValueError, RuntimeError):
                        continue
                    if screened["eligible"] and key and key not in used_scaffolds | parent_keys:
                        scaffold_edits.append(item)
                        used_scaffolds.add(key)
                        if len(scaffold_edits) == 4:
                            break
                hop_children = scaffold_edits + [item for item in hop_children if item not in scaffold_edits]
                other_tool_children = [item for item in other_tool_children if item not in scaffold_edits]
                prioritize_escape = True
            if prioritize_escape:
                hop_children.sort(key=lambda item: item[0] != "graphga_escape")
                ordered_tools = hop_children + other_tool_children
                hop_reserve = min(len(hop_children), max(0, escape_reserve))
            else:
                ordered_tools = list(tool_children)
                hop_reserve = 0

            plan_meta = (plan_payload or {}).get("meta") or {}
            focus_actions = plan_meta.get("focus_parent_actions", [])
            measured_enum_parents = plan_meta.get("underlimit_enum_parents", [])
            measured_enum_parents = list(measured_enum_parents) + [
                parent["smiles"] for parent in plan_meta.get("qed_plateau_parents", [])
            ]
            if near_hit := plan_meta.get("qed_plateau_near_hit_trial"):
                measured_enum_parents.append(near_hit["smiles"])
            focus_tools = {}
            for item in tool_children:
                tool, child = item
                if tool == "enum_edits" and child.get("parent") in focus_actions:
                    focus_tools.setdefault(child["parent"], item)
                if tool == "enum_edits" and child.get("parent") in measured_enum_parents:
                    focus_tools.setdefault((child["parent"], child.get("edit")), item)
            focus_children = list({child["smiles"]: (tool, child) for tool, child in focus_tools.values()}.values())
            if focus_children:
                ordered_tools = [item for item in ordered_tools if item not in focus_children]
                hop_reserve = min(hop_reserve, max(0, config.max_proposals - len(focus_children)))

            enum_merge_reserve = 0
            if campaign_adjustment == "enum_parent_mix":
                enum_tools = [item for item in other_tool_children if item[0] == "enum_edits"]
                shrink_tools = [item for item in enum_tools if item[1].get("edit") == "shrink"]
                grow_tools = [item for item in enum_tools if item[1].get("edit") != "shrink"]
                priority_enum = shrink_tools[:1] + grow_tools[:5]
                if priority_enum:
                    enum_merge_reserve = min(len(priority_enum), config.max_proposals - hop_reserve)
                    first_tools = hop_children if prioritize_escape else []
                    ordered_tools = first_tools + priority_enum + [
                        item for item in ordered_tools
                        if item not in first_tools and item not in priority_enum
                    ]

            designer_props = [
                p for p in list(result.get("proposals") or []) if isinstance(p, dict)
            ]
            if scaffold_routes:
                def scaffold_worker_priority(proposal):
                    source = _hypothesis_tool_name(proposal.get("hypothesis"))
                    return source not in {"de_novo_scaffold", "scaffold_hop_parent", "scaffold_redesign"}

                designer_props.sort(key=scaffold_worker_priority)
            designer_cap = max(
                0, config.max_proposals - hop_reserve - enum_merge_reserve - len(focus_children)
            )

            merged: list[dict] = []
            seen: set[str] = set()
            pending_parents: list[dict] = []

            def _register_parent_smiles(smiles: str) -> str | None:
                try:
                    screened = components.chemistry.screen(smiles)
                except ValueError:
                    return None
                canonical = screened.get("canonical_smiles")
                if not isinstance(canonical, str) or not canonical:
                    return None
                cid = molecule_id(canonical)
                pending_parents.append({
                    "seed_id": cid,
                    "smiles": canonical,
                    "screen_row": screened,
                })
                # Alias raw tool parent SMILES hash when it differs from canonical.
                raw_id = molecule_id(smiles)
                if raw_id != cid:
                    pending_parents.append({
                        "seed_id": raw_id,
                        "smiles": canonical,
                        "screen_row": screened,
                    })
                return cid

            def _take(
                smiles: object,
                parent_id: object,
                hypothesis: str,
                *,
                parent_ids: list[str] | None = None,
                generation_source: str | None = None,
                designer_nominee: bool = False,
                search_mode: str | None = None,
            ) -> None:
                if not isinstance(smiles, str) or not smiles.strip():
                    return
                if smiles in seen or len(merged) >= config.max_proposals:
                    return
                seen.add(smiles)
                row = {
                    "smiles": smiles,
                    "parent_id": parent_id,
                    "hypothesis": hypothesis,
                }
                if parent_ids:
                    row["parent_ids"] = list(parent_ids)
                if generation_source:
                    row["generation_source"] = generation_source
                if search_mode:
                    row["search_mode"] = search_mode
                if designer_nominee:
                    row["designer_nominee"] = True
                merged.append(row)

            def _take_designer(prop: dict) -> None:
                extra = prop.get("parent_ids")
                src = prop.get("generation_source")
                _take(
                    prop.get("smiles"),
                    prop.get("parent_id"),
                    prop.get("hypothesis") or "",
                    parent_ids=extra if isinstance(extra, list) else None,
                    generation_source=src if isinstance(src, str) else None,
                    designer_nominee=prop.get("designer_nominee") is True,
                    search_mode=prop.get("search_mode"),
                )

            def _take_tool(tool_name: object, child: dict) -> None:
                if not isinstance(child, dict):
                    return
                before = len(merged)
                parent_ids: list[str] = []
                for parent_smi in _tool_child_parent_smiles(child):
                    pid = _register_parent_smiles(parent_smi)
                    if pid and pid not in parent_ids:
                        parent_ids.append(pid)
                hyp = hypothesis_for(str(tool_name), child)
                if parent_ids:
                    hyp = f"{hyp}|parent_ids={','.join(parent_ids)}"
                mode = None
                if tool_name in {"scaffold_hop_retrieve", "pick_dockstring_seeds", "graphga_escape"}:
                    mode = "explore"
                elif tool_name == "brics_crossover" and len(parent_ids) > 1:
                    mode = "diverse"
                _take(
                    child.get("smiles"),
                    parent_ids[0] if parent_ids else None,
                    hyp,
                    parent_ids=parent_ids or None,
                    generation_source=str(tool_name) if tool_name else None,
                    search_mode=mode,
                )
                if len(merged) > before and isinstance(tool_name, str):
                    counts[tool_name] = counts.get(tool_name, 0) + 1

            counts: dict[str, int] = {}
            n_designer = 0

            def _take_designer_counted(prop: dict) -> None:
                nonlocal n_designer
                before = len(merged)
                _take_designer(prop)
                if len(merged) > before:
                    n_designer += 1

            # Keep the focus edit's lineage when another source proposes the same SMILES.
            for tool_name, child in focus_children:
                _take_tool(tool_name, child)

            # Pass 1: designer up to reserved remaining capacity.
            for prop in designer_props[:designer_cap]:
                _take_designer_counted(prop)

            # Pass 2: hop tools first when prioritizing, then other tools.
            for tool_name, child in ordered_tools:
                _take_tool(tool_name, child)

            # Pass 3: leftover designer into any remaining seats.
            if hop_reserve or enum_merge_reserve or focus_children:
                for prop in designer_props[designer_cap:]:
                    _take_designer_counted(prop)

            tool_parent_refs.clear()
            tool_parent_refs.extend(pending_parents)

            if pose_filter_plan and pose_filter_plan.get("enabled"):
                try:
                    from strategy_planner.pose_filter import pose_filter_proposals

                    filtered = pose_filter_proposals(
                        merged,
                        run_dir=run_dir,
                        min_ifp_similarity=float(
                            pose_filter_plan.get("min_ifp_similarity", 0.35)
                        ),
                        apply_to_sources=list(
                            pose_filter_plan.get("apply_to_sources") or []
                        ),
                    )
                    write_json(
                        directory / "pose_filter.json",
                        filtered.model_dump(mode="json"),
                    )
                    if filtered.status == "ok" and filtered.kept:
                        merged = list(filtered.kept)[: config.max_proposals]
                except Exception as exc:
                    _notify(
                        progress,
                        f"Pose filter skipped ({type(exc).__name__}).",
                    )

            bits = [f"{n_designer} designer"]
            for tool_name, n in counts.items():
                if n:
                    bits.append(f"{n} {tool_name}")
            _notify(
                progress,
                f"Merged {' + '.join(bits)} into proposals "
                f"(cap {config.max_proposals}).",
            )
            return {
                **result,
                "proposals": merged,
            }
        except Exception as exc:
            _notify(
                progress,
                f"Controller merge skipped ({type(exc).__name__}); continuing.",
            )
            return result

    generated = stage(
        "generation",
        _generate_with_crossover,
        label=generation_label,
        detail=generation_detail,
    )
    _notify(progress, f"Generation: {len(generated['proposals'])} proposals ready.")
    if generated.get("warnings"):
        for warning in generated["warnings"][:8]:
            _notify(progress, f"Generation warning: {warning}")

    # Niche/backtrack local parents must exist in the ledger before parent_id checks.
    _register_local_parents(
        store,
        components.chemistry,
        seeds=seeds,
        plan_payload=plan_payload or context.get("planner_response"),
        progress=progress,
    )
    # Tool-operator parents (enum/crossover/aza/halo/…) resolved at merge time.
    if tool_parent_refs:
        known = set(store.molecule_ids())
        registered = 0
        for ref in tool_parent_refs:
            sid = ref.get("seed_id")
            if not isinstance(sid, str) or sid in known:
                continue
            screened = ref.get("screen_row")
            smi = ref.get("smiles")
            if not isinstance(screened, dict):
                if not isinstance(smi, str):
                    continue
                try:
                    screened = components.chemistry.screen(smi)
                except ValueError:
                    continue
            store.add_molecule(
                0,
                {**screened, "candidate_id": sid, "role": "parent"},
            )
            known.add(sid)
            registered += 1
        if registered:
            _notify(
                progress,
                f"Registered {registered} tool parent molecule(s) for screening.",
            )

    # 3. Validate/deduplicate proposals and remember their identities for later rounds.
    rows = stage(
        "screening",
        lambda: _screen(
            generated["proposals"],
            components.chemistry,
            store.molecule_ids(),
            docked_ids=store.docked_molecule_ids(),
        ),
        label="[2/5] Chemistry screening",
    )
    for row in rows:
        if row["candidate_id"]:
            store.add_molecule(rid, row)

    # 4. ChemProp runs once per batch; legacy predictors still run individually.
    # Both paths populate the same per-molecule checkpoints and reports.
    eligible = [r for r in rows if r["eligible"]]
    _notify(progress, f"[3/5] Scoring: {len(eligible)} eligible molecules.", kind="stage",
            stage="prediction_batch", state="running", detail=f"{len(eligible)} eligible molecules")
    if not eligible:
        _notify(progress, "Scoring skipped: no eligible molecules.")
    elif hasattr(components.predictor, "predict_many"):
        _predict_batch(store, rid, components.predictor, rows, stage, progress)
    else:
        pending = sum((store.stage(rid, f"prediction:{r['candidate_id']}") or {}).get("status")
                      not in {"completed", "failed"} for r in eligible)
        _notify(progress, f"Scoring: {pending} new predictions needed; saved outcomes are reused.")
    scored = []
    for row in rows:
        if not row["eligible"]:
            continue
        name = f"prediction:{row['candidate_id']}"
        previous = store.stage(rid, name)
        if previous and previous["status"] == "failed":
            # Keep failed predictions visible in reports without retrying them on resume.
            continue
        try:
            prediction = stage(name, lambda row=row: components.predictor.predict(row["canonical_smiles"]).to_dict())
            Measurement(**prediction)
            scored.append({**row, "prediction": prediction})
        except Exception:
            continue
    _notify(progress, f"Scoring finished: {len(scored)} scored, {len(eligible) - len(scored)} failed.",
            kind="counts", phase="Scoring", detail=f"{len(scored)} scored · {len(eligible) - len(scored)} failed",
            failed=bool(len(eligible) - len(scored)), skipped=not eligible)

    # Map ChemProp docking predictions into the run's optimization metric before selection /
    # docking-budget allocation so the shortlist optimizes the configured objective.
    scored = _apply_optimization_metric(scored, components)

    saved_selection_ids = {
        row["candidate_id"] for row in store.payload(rid, "selection", [])
    }

    # Early rounds: force-dock undocked starter elites so known-score parents enter the
    # live ranking (otherwise SAR can drift while portfolio scores stay phantom).
    if config.round_id <= 4 and seeds:
        docked_ids = set(store.docked_molecule_ids()) - saved_selection_ids
        scored_by_id = {r["candidate_id"]: r for r in scored}
        injected = 0
        for seed in seeds:
            cid = seed.get("candidate_id")
            if (
                not isinstance(cid, str)
                or not seed.get("eligible")
                or cid in docked_ids
            ):
                continue
            # Already scored (e.g. regenerated): still mark for reserved docking.
            if cid in scored_by_id:
                scored_by_id[cid]["force_starter_dock"] = True
                injected += 1
                continue
            name = f"prediction:{cid}"
            previous = store.stage(rid, name)
            prediction = None
            if previous and previous["status"] == "completed":
                prediction = previous.get("payload")
            elif not (previous and previous["status"] == "failed"):
                try:
                    prediction = stage(
                        name,
                        lambda s=seed: components.predictor.predict(
                            s["canonical_smiles"]
                        ).to_dict(),
                    )
                    Measurement(**prediction)
                except Exception:
                    prediction = None
            if prediction is None:
                # ChemProp can fail on odd scaffolds; still reserve a docking slot.
                prediction = {
                    "direction": "minimize",
                    "endpoint": "F2_docking_score",
                    "score": -10.0,
                    "units": "kcal/mol",
                }
            row = {**seed, "prediction": prediction, "force_starter_dock": True}
            scored.append(row)
            scored_by_id[cid] = row
            injected += 1
        if injected:
            scored = _apply_optimization_metric(scored, components)
            _notify(
                progress,
                f"Starter force-dock: queued {injected} undocked seed elite(s).",
                kind="selection",
            )

    # Self-seeding: live-dock plateau reseed / basin pulls (dataset scores ≠ live F2).
    # Without this, pick_dockstring_seeds only becomes explore *parents* and the
    # campaign never builds a real parent pool from its own retrieval.
    try:
        reseed_path = run_dir / f"round_{config.round_id:03d}" / "plateau_reseed.json"
        reseed_smiles: list[str] = []
        if reseed_path.is_file():
            payload = json.loads(reseed_path.read_text(encoding="utf-8"))
            for row in payload.get("candidates") or []:
                if isinstance(row, dict) and isinstance(row.get("smiles"), str):
                    reseed_smiles.append(row["smiles"])
            parents = payload.get("parents") or {}
            if isinstance(parents, dict):
                for role in ("candidates", "diverse", "explore"):
                    for row in parents.get(role) or []:
                        if isinstance(row, dict) and isinstance(row.get("smiles"), str):
                            reseed_smiles.append(row["smiles"])
        # Deduplicate
        seen_reseed: set[str] = set()
        uniq_reseed: list[str] = []
        for smi in reseed_smiles:
            if smi not in seen_reseed:
                seen_reseed.add(smi)
                uniq_reseed.append(smi)
        try:
            n_force_reseed = int(
                (planner_settings or {}).get("reseed_force_dock_slots", 8) or 0
            )
        except (TypeError, ValueError):
            n_force_reseed = 8
        if uniq_reseed and n_force_reseed > 0:
            docked_ids = set(store.docked_molecule_ids()) - saved_selection_ids
            scored_by_id = {r["candidate_id"]: r for r in scored}
            injected_r = 0
            for smi in uniq_reseed:
                if injected_r >= n_force_reseed:
                    break
                try:
                    from rdkit import Chem

                    mol = Chem.MolFromSmiles(smi)
                    if mol is None:
                        continue
                    canon = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
                except Exception:
                    continue
                cid = molecule_id(canon)
                if cid in docked_ids:
                    continue
                if cid in scored_by_id:
                    scored_by_id[cid]["force_starter_dock"] = True
                    scored_by_id[cid]["force_reseed_dock"] = True
                    injected_r += 1
                    continue
                name = f"prediction:{cid}"
                previous = store.stage(rid, name)
                prediction = None
                if previous and previous["status"] == "completed":
                    prediction = previous.get("payload")
                elif not (previous and previous["status"] == "failed"):
                    try:
                        prediction = stage(
                            name,
                            lambda s=canon: components.predictor.predict(s).to_dict(),
                        )
                        Measurement(**prediction)
                    except Exception:
                        prediction = None
                if prediction is None:
                    prediction = {
                        "direction": "minimize",
                        "endpoint": "F2_docking_score",
                        "score": -10.0,
                        "units": "kcal/mol",
                    }
                row = {
                    "candidate_id": cid,
                    "canonical_smiles": canon,
                    "smiles": canon,
                    "eligible": True,
                    "status": "eligible",
                    "role": "reseed_parent",
                    "proposal": {
                        "smiles": canon,
                        "hypothesis": f"pick_dockstring_seeds|role=force_dock|parent={canon}",
                        "mode": "explore",
                    },
                    "prediction": prediction,
                    "force_starter_dock": True,
                    "force_reseed_dock": True,
                }
                scored.append(row)
                scored_by_id[cid] = row
                injected_r += 1
            if injected_r:
                scored = _apply_optimization_metric(scored, components)
                _notify(
                    progress,
                    f"Reseed force-dock: queued {injected_r} basin/self-seed parent(s).",
                    kind="selection",
                )
    except Exception as exc:
        _notify(
            progress,
            f"Reseed force-dock skipped ({type(exc).__name__}); continuing.",
            kind="selection",
        )

    # 5. Bound this shortlist by per-round batch size, optional planner dock_k, and remaining budget.
    # ChemProp ceiling band: when any pred is <= threshold, prefer a larger batch (ranking is weak).
    # Escape-active rounds may raise docking_budget / batch via escape_docking_* settings.
    settings_pre = planner_settings or {}
    prev_dir_pre = (
        run_dir / f"round_{config.round_id - 1:03d}"
        if config.round_id > 1
        else None
    )
    best_dock_pre, rsi_pre = _prev_best_and_rsi(prev_dir_pre)
    escape_pre = _peek_escape_decision(
        run_dir=run_dir,
        settings=settings_pre,
        prev_dir=prev_dir_pre,
        best_score=best_dock_pre,
        rounds_since_improvement=rsi_pre,
    )
    qed_plateau_budget = not campaign_adjustment and _qed_plateau_active(settings_pre, rsi_pre)
    eff_budget, eff_batch = _effective_escape_dock_caps(
        settings_pre, config, escape_active=bool(escape_pre.active) and not qed_plateau_budget,
        escape_reason=escape_pre.reason,
    )
    if eff_budget != config.docking_budget or eff_batch != config.docking_batch_size:
        from dataclasses import replace

        _notify(
            progress,
            f"Escape dock caps: raising budget/batch "
            f"{config.docking_budget}/{config.docking_batch_size}→{eff_budget}/{eff_batch} "
            f"(reason={escape_pre.reason}).",
            kind="selection",
        )
        config = replace(
            config, docking_budget=int(eff_budget), docking_batch_size=int(eff_batch)
        )

    batch_cap = config.docking_batch_size
    if planned_dock_k is not None and escape_pre.reason != "rsi" and not qed_plateau_budget:
        batch_cap = min(batch_cap, int(planned_dock_k))
    batch_cap, n_ceiling = _chemprop_ceiling_batch_cap(scored, config, batch_cap)
    if n_ceiling and batch_cap > config.docking_batch_size:
        _notify(
            progress,
            f"ChemProp ceiling: {n_ceiling} pred≤{config.chemprop_ceiling_threshold}; "
            f"raising dock batch {config.docking_batch_size}→{batch_cap}.",
            kind="selection",
        )
    limit = min(batch_cap, max(0, store.remaining(config.docking_budget, config.budget_round_id)))

    def selection_context():
        # What a context-aware selector may use; built only if selection actually runs.
        return {"round_id": rid, "target": config.target, "seeds": seeds, "generation": generated,
                "attempts": [a for a in store.attempts() if a["status"] == "completed"]}

    def choose():
        settings = planner_settings or {}
        prev_dir = (
            run_dir / f"round_{config.round_id - 1:03d}"
            if config.round_id > 1
            else None
        )
        best_dock, rsi = _prev_best_and_rsi(prev_dir)
        display = str(settings.get("display_score") or "")
        measured_followup = False
        if (
            control.get("stop_at_objective") is not None
            and str(config.target).upper() == "F2"
            and display in {"docking", "f2_qed_pen"}
            and rsi in {0, 1}
        ):
            for previous_round in range(rid - 1, max(1, rid - 3), -1):
                report_path = run_dir / f"round_{previous_round:03d}" / "docking_analysis.json"
                if not report_path.is_file():
                    continue
                improvement = json.loads(report_path.read_text(encoding="utf-8")).get("improvement") or {}
                measured_followup = (
                    improvement.get("improved") is True
                    and (improvement.get("delta_vs_best") or 0) >= 0.1
                )
                if measured_followup:
                    break
        selection_pool = scored
        anti_grease_info = None
        hard_ban_info = None

        from strategy_planner.escape_budget import (
            ensure_min_explore_allocation,
            escape_report_block,
            write_force_rounds,
        )

        escape_decision = escape_pre

        if display == "f2_qed_pen":
            from strategy_planner.chemotype_bans import (
                filter_banned_chemotypes,
                resolve_hard_ban_smarts,
            )

            ban_smarts = resolve_hard_ban_smarts(settings)
            selection_pool, hard_ban_info = filter_banned_chemotypes(
                selection_pool, smarts_list=ban_smarts
            )
            if hard_ban_info and hard_ban_info.get("n_skipped"):
                _notify(
                    progress,
                    f"Hard chemotype ban: skipped {hard_ban_info['n_skipped']} "
                    f"(sulfonamide/adamantyl/etc.).",
                    kind="selection",
                )
            grease_floor = float(settings.get("anti_grease_qed_floor", 0.5))
            # Escape rounds: stricter floor so explore seats stay druglike.
            if escape_decision.active:
                escape_grease = settings.get("escape_anti_grease_qed_floor")
                if escape_grease is not None:
                    try:
                        grease_floor = max(grease_floor, float(escape_grease))
                    except (TypeError, ValueError):
                        pass
            selection_pool, anti_grease_info = _filter_anti_grease(
                selection_pool,
                qed_floor=grease_floor,
                best_f=best_dock,
            )
            if anti_grease_info and anti_grease_info.get("n_skipped"):
                _notify(
                    progress,
                    f"Anti-grease: skipped {anti_grease_info['n_skipped']} "
                    f"QED<{grease_floor:.2f} (kept only if pred-f < run-best).",
                    kind="selection",
                )
        n_reserve, campaign_info = _effective_enum_grow_me_slots(
            settings,
            best_dock=best_dock,
            rounds_since_improvement=rsi,
        )
        # MCTS escape/reseed: read policy from this round's strategy artifact.
        mcts_pol = None
        sd = None
        try:
            sd_path = run_dir / f"round_{config.round_id:03d}" / "strategy_decision.json"
            if sd_path.is_file():
                sd = json.loads(sd_path.read_text(encoding="utf-8"))
                mcts_pol = _mcts_policy_from_strategy(sd if isinstance(sd, dict) else None)
        except (OSError, json.JSONDecodeError, TypeError):
            mcts_pol = None
            sd = None
        mcts_escape_like = mcts_pol in {"escape", "reseed"}
        # Also force hop docks when strategist is diversifying / RSI-stalled even
        # if MCTS macro is off — otherwise hops sit not_selected while enum fills.
        strategy_stance = sd.get("stance") if isinstance(sd, dict) else None
        diversify_escape = strategy_stance == "diversify"
        try:
            hop_rsi = int(settings.get("escape_hop_min_rsi", 3) or 3)
        except (TypeError, ValueError):
            hop_rsi = 3
        force_hop_docks = bool(
            mcts_escape_like or diversify_escape or int(rsi or 0) >= hop_rsi
        )

        force_starter_rows = [r for r in selection_pool if r.get("force_starter_dock")]
        force_starter_rows = force_starter_rows[:limit]
        # Selection ledger requires {candidate_id, reason}; raw scored rows crash export.
        force_starters = [
            {
                "candidate_id": r["candidate_id"],
                "reason": "starter_force_dock | undocked seed elite reserved for live DOCKSTRING",
            }
            for r in force_starter_rows
            if isinstance(r.get("candidate_id"), str)
        ]
        reserved_ids = {r["candidate_id"] for r in force_starters}
        after_force = max(0, limit - len(force_starters))
        archive_champ = _archive_champion_smiles(prev_dir)
        champ_murcko = _murcko_of_smiles(archive_champ) if archive_champ else None
        scored_by_id = {
            r["candidate_id"]: r
            for r in selection_pool
            if isinstance(r, dict) and isinstance(r.get("candidate_id"), str)
        }
        ban_murckos = {champ_murcko} if champ_murcko else set()

        from docking_selection.selector import PortfolioSelector

        batch = None
        base_selector = components.selector
        if (str(config.target).upper() == "F2" and display in {"docking", "f2_qed_pen"}
                and isinstance(base_selector, PortfolioSelector)
                and base_selector.config.max_per_scaffold is not None):
            from docking_selection.batch_allocator import ScaffoldLedger

            scaffold_cap = base_selector.config.max_per_scaffold
            if rid <= int(control.get("scaffold_cap_through_round") or 0):
                scaffold_cap = max(scaffold_cap, min(4, int(control.get("scaffold_cap") or 0)))
            if measured_followup:
                scaffold_cap = max(scaffold_cap, 3 if display == "f2_qed_pen" else 2)
            if campaign_adjustment == "enum_parent_mix":
                scaffold_cap = max(scaffold_cap, 2)
            batch = ScaffoldLedger(
                scaffold_cap,
                base_selector.fingerprinter.scaffold,
                selection_pool,
            )

        followup_round = None
        followup_reserved = []
        plateau_enum_reserved = []
        seed_admitted_early = False
        underlimit_plateau = False
        underlimit_prior_best = None
        raw_trial = ((plan_payload or {}).get("meta") or {}).get("raw_f2_near_hit_trial")
        raw_trial_reserved = []
        nomination_reserved = []
        nomination_pair = None
        if batch is not None:
            earlier = [attempt for attempt in store.attempts() if attempt["round_id"] < rid]
            parent_smiles = {
                row["candidate_id"]: row["canonical_smiles"] for row in earlier + seeds
                if row.get("candidate_id") and row.get("canonical_smiles")
            }
            parent_smiles.update((row["seed_id"], row["smiles"]) for row in tool_parent_refs)

            def parents_for(row):
                proposal = row.get("proposal") or {}
                parents = [parent_smiles.get(pid) for pid in _proposal_parent_ids(proposal)]
                parents.append(_hypothesis_parent_smiles(proposal.get("hypothesis")))
                return parents

            if settings.get("qed_scaffold_redesign") and display == "f2_qed_pen":
                selection_pool = [
                    row for row in selection_pool
                    if (row.get("proposal") or {}).get("generation_source") != "scaffold_redesign"
                    or batch.is_escape(row, parents_for(row), None)
                ]

            if display == "docking" and control.get("designer_nomination_pair") and after_force >= 2:
                force_starters = batch.admit("seed", force_starters)
                seed_admitted_early = True
                reserved_ids = {row["candidate_id"] for row in force_starters}
                nomination_reserved, nomination_pair = _designer_nomination_pair(
                    (row for row in selection_pool if row["candidate_id"] not in reserved_ids),
                    earlier + nomination_anchors, batch, base_selector, parent_cutoff=parent_cutoff,
                )
                reserved_ids.update(row["candidate_id"] for row in nomination_reserved)
                after_force = limit - len(reserved_ids)

            if display == "docking" and control.get("underlimit_followup"):
                measured_parents = _underlimit_measured_parents(earlier)
                underlimit_prior_best = min((score for score, _ in measured_parents.values()), default=None)
                followup_round, followup_reserved = _underlimit_followup(
                    run_dir, rid, measured_parents,
                    [row for row in selection_pool if row["candidate_id"] not in reserved_ids and (
                        not raw_trial or raw_trial["candidate_id"] not in _proposal_parent_ids(row.get("proposal"))
                    )],
                    batch, force_starters, limit, max_picks=1 if raw_trial else 2,
                )
                seed_admitted_early = followup_round is not None
                underlimit_plateau = followup_round is None and _underlimit_enum_block(rsi)
                if (underlimit_plateau or raw_trial) and not seed_admitted_early:
                    force_starters = batch.admit("seed", force_starters)
                    seed_admitted_early = True
                reserved_ids = {row["candidate_id"] for row in force_starters}
                reserved_ids.update(row["candidate_id"] for row in followup_reserved)
                after_force = limit - len(reserved_ids)
                if raw_trial and after_force and len(followup_reserved) < 2:
                    cid = raw_trial["candidate_id"]
                    raw_trial_reserved = _pick_qed_plateau_followup(
                        [row for row in selection_pool if row["candidate_id"] not in reserved_ids],
                        [raw_trial], batch, limit=1, weight=0, use_predicted_f=False,
                        eligible=lambda smiles: (
                            not (base_selector.config.exclude_reference_members and base_selector.reference is not None
                                 and smiles in base_selector.reference)
                            and (base_selector.dockability is None or base_selector.dockability.check(smiles).ok)
                        ),
                        fingerprint=base_selector.fingerprinter, history={cid: []},
                    )
                    for pick in raw_trial_reserved:
                        pick.update(selection_basis="near_hit_trial", reason=f"raw_f2_near_hit_trial | parent={cid}")
                    reserved_ids.update(pick["candidate_id"] for pick in raw_trial_reserved)
                    after_force -= len(raw_trial_reserved)
                    selection_pool = [row for row in selection_pool
                                      if (row.get("proposal") or {}).get("parent_id") != cid
                                      or row["candidate_id"] in reserved_ids]
                if underlimit_plateau:
                    plateau_enum_reserved = _pick_underlimit_plateau_enum(
                        (row for row in selection_pool if row["candidate_id"] not in reserved_ids),
                        batch, measured=measured_parents,
                        tested=_underlimit_tested_edits(store, earlier), available=after_force,
                        max_picks=2 - len(raw_trial_reserved),
                    )
                    reserved_ids.update(row["candidate_id"] for row in plateau_enum_reserved)
                    after_force -= len(plateau_enum_reserved)

        try:
            qed_w = float(settings.get("qed_pen_weight", 10.0))
        except (TypeError, ValueError):
            qed_w = 10.0
        campaign_reserved = []
        if campaign_adjustment:
            campaign_pool = [
                row for row in selection_pool if row["candidate_id"] not in reserved_ids
            ]
            if campaign_adjustment == "qed_scout":
                if batch is not None:
                    incumbent_key = batch.key(archive_champ)
                    campaign_pool = [
                        row for row in campaign_pool
                        if batch.is_escape(row, parents_for(row), incumbent_key)
                    ]
                campaign_reserved = _pick_qed_scout_docks(
                    campaign_pool, n=min(8, after_force), weight=qed_w,
                    incumbent_scaffold=champ_murcko,
                )
            elif campaign_adjustment == "enum_parent_mix":
                campaign_reserved = _pick_plateau_enum_docks(
                    campaign_pool, n=min(n_reserve, after_force)
                )
            reserved_ids.update(row["candidate_id"] for row in campaign_reserved)
            after_force -= len(campaign_reserved)

        try:
            hop_max_delta = float(
                settings.get("hop_predicted_f_max_delta", 2.25) or 2.25
            )
        except (TypeError, ValueError):
            hop_max_delta = 2.25
        try:
            other_margin = float(
                settings.get("other_murcko_f_margin", 2.25) or 2.25
            )
        except (TypeError, ValueError):
            other_margin = 2.25
        try:
            productive_margin = float(
                settings.get("near_miss_productive_margin", 1.0) or 1.0
            )
        except (TypeError, ValueError):
            productive_margin = 1.0

        # Adaptive mix: polish after new best; deepen when near-misses almost-win;
        # escape only on sterile plateaus — not permanent 5 escape / 2 local.
        n_near_miss_tight = 0
        if display == "f2_qed_pen" and best_dock is not None:
            n_near_miss_tight = _count_near_miss_f(
                selection_pool,
                run_best_f=best_dock,
                margin=productive_margin,
                weight=qed_w,
                require_murcko=champ_murcko,
            )
        # Adaptive polish/deepen/escape mix for both QED-pen and raw F2 underlimit.
        # Escape-budget phase_a also counts as plateau pressure so far-from-soft
        # runs get a real escape floor (not just hop tokens with escape_floor=0).
        measured_near_best_gain = False
        if display == "f2_qed_pen" and best_dock is not None:
            for recent_round in range(max(1, rid - 2), rid):
                path = run_dir / f"round_{recent_round:03d}" / "docking_analysis.json"
                try:
                    recent = json.loads(path.read_text(encoding="utf-8")).get("ranking") or []
                except (OSError, json.JSONDecodeError):
                    continue
                measured_near_best_gain = any(
                    row.get("mode") == "local"
                    and row.get("baseline_source") == "docked_in_run"
                    and (row.get("parent_improvement") or 0) > 0
                    and row["score"] <= best_dock + productive_margin
                    for row in recent
                )
                if measured_near_best_gain:
                    break
        dock_mix = _resolve_f2_plateau_dock_mix(
            settings,
            rsi=rsi,
            n_near_miss_tight=n_near_miss_tight,
            force_hop_docks=bool(force_hop_docks or escape_decision.active),
            diversify_escape=bool(diversify_escape or escape_decision.active),
            measured_near_best_gain=measured_near_best_gain,
        )
        if rid <= int(control.get("lineage_deepen_through_round") or 0):
            dock_mix.update(
                n_champ=max(2, dock_mix["n_champ"]),
                n_near=max(2, dock_mix["n_near"]),
                ban_champ_murcko=False,
                escape_floor=min(dock_mix["escape_floor"], max(2, limit // 3)),
            )
        if measured_followup:
            dock_mix["n_champ"] = max(3, dock_mix["n_champ"])
            if dock_mix["same_murcko_cap"]:
                dock_mix["same_murcko_cap"] = max(2, dock_mix["same_murcko_cap"])
            _notify(
                progress, "Measured improvement: giving its lineage extra selection slots.",
                kind="selection",
            )
        plateau_escape = bool(dock_mix.get("plateau_escape"))
        ban_champ_murcko = bool(dock_mix.get("ban_champ_murcko"))
        escape_floor = max(0, int(dock_mix.get("escape_floor") or 0))
        n_focus_dock = max(0, int(dock_mix.get("n_focus") or 0))
        n_near = max(0, int(dock_mix.get("n_near") or 0))
        n_family = max(0, int(dock_mix.get("n_family") or 0))
        n_champ_dock = max(0, int(dock_mix.get("n_champ") or 0))
        n_hop = max(0, int(dock_mix.get("n_hop") or 0))
        n_other = max(0, int(dock_mix.get("n_other") or 0))
        same_murcko_cap = max(0, int(dock_mix.get("same_murcko_cap") or 0))
        dock_mix_mode = str(dock_mix.get("mode") or "normal")
        # High-RSI pivot: near-miss seats were champ-local polish — drop them.
        if ban_champ_murcko:
            n_near = 0
            n_family = 0
            n_champ_dock = 0
            same_murcko_cap = 0

        focus_smiles: list[str] = []
        focus_seeds: list[str] = []
        focus_reserved: list[dict] = []
        near_miss_reserved: list[dict] = []
        family_reserved: list[dict] = []
        champ_reserved: list[dict] = []
        hop_reserved: list[dict] = []
        graphga_reserved: list[dict] = []
        coverage_probe_audit = None
        redesign_probe = []
        graphga_slots = int(settings.get("qed_graphga_reserved_slots", 2))
        other_murcko_reserved: list[dict] = []
        explore_reserved: list[dict] = []
        pred_f_fill_reserved: list[dict] = []

        # --- Escape floor first when mode says so (hops → other-Murcko → explore) ---
        escape_budget = max(0, min(escape_floor, after_force)) if plateau_escape else 0
        use_pred_f = display == "f2_qed_pen"
        qed_plateau_split = batch is not None and not campaign_adjustment and _qed_plateau_active(settings, rsi)
        strong_pivot = qed_plateau_split or (
            use_pred_f and batch is not None and plateau_escape
            and bool(dock_mix.get("escape_timed_out")) and campaign_adjustment != "qed_scout"
        )
        qed_followup_requested = 0
        qed_followup_reserved = []
        qed_parents = []
        qed_tracked_families = []
        qed_retired_parents = {}
        qed_dock_effort = {}
        qed_dock_limit = settings.get("qed_followup_max_docks_without_gain", 0)
        qed_escape_excluded_families = set()

        def escape_eligible(smiles):
            return not (
                base_selector.config.exclude_reference_members
                and base_selector.reference is not None and smiles in base_selector.reference
            ) and (base_selector.dockability is None or base_selector.dockability.check(smiles).ok)

        if qed_plateau_split:
            plateau_escape = True
            dock_mix_mode = "escape"
            escape_floor = min(4, limit)
            escape_budget = escape_floor
            qed_followup_requested = min(5, limit - escape_budget)
            meta = (plan_payload or {}).get("meta") or {}
            if "qed_plateau_retired_parents" in meta and (
                not qed_dock_limit or "qed_plateau_docks_since_parent_gain" in meta
            ):
                qed_parents = meta["qed_plateau_parents"]
                qed_tracked_families = meta["qed_plateau_tracked_families"]
                qed_retired_parents = meta["qed_plateau_retired_parents"]
                qed_dock_effort = meta.get("qed_plateau_docks_since_parent_gain") or {}
            else:
                qed_retired_parents, qed_dock_effort = _qed_parent_retirement(
                    run_dir, rid, earlier, qed_dock_limit,
                )
                qed_parents, qed_tracked_families = _qed_plateau_parents(
                    run_dir, rid, earlier, best_dock, _optimization_metric(components),
                    base_selector.fingerprinter, retired=qed_retired_parents,
                )
            qed_escape_excluded_families = set(qed_tracked_families)
            qed_escape_excluded_families.update(batch.key(parent["smiles"]) for parent in qed_parents)
            remaining_docks = None
            fallback_parent_id = meta.get("qed_potency_fallback_parent_id")
            if qed_dock_limit or fallback_parent_id:
                remaining_docks = {}
                for parent in qed_parents:
                    cid = parent["candidate_id"]
                    capacity = qed_dock_limit - qed_dock_effort.get(cid, 0) if qed_dock_limit else qed_followup_requested
                    remaining_docks[cid] = min(2, capacity) if cid == fallback_parent_id else capacity
            near_hit = meta.get("qed_plateau_near_hit_trial")
            near_hit_probe = []
            if near_hit and qed_followup_requested > 1:
                near_hit_probe = _pick_qed_plateau_followup(
                    selection_pool, [near_hit], batch, limit=1, weight=qed_w,
                    eligible=escape_eligible, fingerprint=base_selector.fingerprinter,
                    history={near_hit["candidate_id"]: []},
                )
                for pick in near_hit_probe:
                    pick.update(selection_basis="near_hit_trial", reason=f"qed_near_hit_trial | {pick['reason']}")
            high_qed_probe_enabled = (
                bool(settings.get("qed_plateau_high_qed_probe"))
                and not settings.get("qed_plateau_near_hit_trial") and qed_followup_requested > 1
            )
            high_qed_probe = []
            if high_qed_probe_enabled:
                high_qed_probe = _pick_qed_plateau_high_qed_probe(
                    selection_pool, earlier, batch, best=best_dock,
                    qed_floor=float(settings.get("qed_niche_floor", 0.70)),
                    min_similarity=float(settings.get("high_qed_min_parent_similarity", 0.6)),
                    metric=_optimization_metric(components), eligible=escape_eligible,
                    excluded_parents=set(qed_retired_parents) | {parent["candidate_id"] for parent in qed_parents},
                )
            qed_followup_reserved = _pick_qed_plateau_followup(
                selection_pool, qed_parents, batch,
                limit=qed_followup_requested - len(high_qed_probe) - len(near_hit_probe),
                weight=qed_w, eligible=escape_eligible, fingerprint=base_selector.fingerprinter,
                history=_recent_qed_siblings(run_dir, rid, qed_parents),
                remaining_docks=remaining_docks,
            )
            qed_followup_reserved.extend(high_qed_probe)
            qed_followup_reserved.extend(near_hit_probe)
            force_starters = []
            reserved_ids = {row["candidate_id"] for row in qed_followup_reserved}
            capped_trial_parents = {cid for cid in (fallback_parent_id, near_hit and near_hit["candidate_id"]) if cid}
            if capped_trial_parents:
                # Keep the trial cap in force when the other lanes fill their slots.
                selection_pool = [
                    row for row in selection_pool
                    if (row.get("proposal") or {}).get("parent_id") not in capped_trial_parents
                    or row["candidate_id"] in reserved_ids
                ]
            after_force = limit - len(reserved_ids)
            n_focus_dock = n_near = n_family = n_champ_dock = n_reserve = 0
        elif strong_pivot:
            escape_budget = min(escape_floor, limit - len(campaign_reserved))
            force_starters = batch.admit("seed", force_starters[:limit - escape_budget - len(campaign_reserved)])
            seed_admitted_early = True
            reserved_ids = {row["candidate_id"] for row in force_starters + campaign_reserved}
            after_force = limit - len(reserved_ids)
        if campaign_adjustment == "qed_scout":
            n_focus_dock = min(n_focus_dock, 2)
            n_near = max(n_near, 2)

        focus_actions = ((plan_payload or {}).get("meta") or {}).get("focus_parent_actions", [])
        focus_action_reserved = []
        focus_action_limit = 0 if strong_pivot else min(n_focus_dock, after_force, len(focus_actions))
        if focus_action_limit:
            if ban_champ_murcko and archive_champ:
                from strategy_planner.parent_board import strip_banned_scaffold_parents

                focus_actions, _ = strip_banned_scaffold_parents(
                    focus_actions, ban_keys=None, champ_smiles=archive_champ
                )
            unavailable = reserved_ids | store.docked_molecule_ids()
            focus_action_reserved = _pick_focus_parent_docks(
                [row for row in selection_pool if row["candidate_id"] not in unavailable],
                n=min(focus_action_limit, len(focus_actions)),
                focus_parents=focus_actions,
                use_predicted_f=True,
                weight=qed_w,
                one_per_parent=True,
            )
            reserved_ids.update(row["candidate_id"] for row in focus_action_reserved)
            after_force -= len(focus_action_reserved)
            n_focus_dock -= len(focus_action_reserved)

        escape_budget = min(escape_budget, after_force)
        escape_requested = min(
            after_force, escape_budget if plateau_escape else n_hop if force_hop_docks else 0
        )
        uncapped_escape_requested = escape_requested
        raw_supply_aware = batch is not None and display == "docking" and control.get("underlimit_followup")
        if batch is not None and escape_requested and campaign_adjustment != "qed_scout":
            margin = other_margin
            if strong_pivot:
                margin = max(margin, float(settings.get("pivot_hop_predicted_f_max_delta") or 4.0))
            escape_pool = [
                row for row in selection_pool
                if row["candidate_id"] not in reserved_ids
                and (not qed_plateau_split
                     or batch.keys[row["candidate_id"]] not in qed_escape_excluded_families)
            ]
            if raw_supply_aware:
                escape_requested = min(escape_requested, batch.available_capacity(escape_pool))
            escape_options = dict(
                parents_for=parents_for,
                incumbent=archive_champ,
                attempts=earlier,
                rank=lambda row: _row_rank_score(row, use_predicted_f=use_pred_f, weight=qed_w),
                ceiling=None if best_dock is None else best_dock + margin,
                strong_pivot=strong_pivot,
                eligible=escape_eligible if strong_pivot else None,
            )
            if qed_plateau_split and settings.get("qed_graphga_escape") and graphga_slots:
                from docking_selection.fingerprints import max_similarity

                fp = base_selector.fingerprinter
                graph_pool = {
                    row["candidate_id"]: row for row in escape_pool
                    if (row.get("proposal") or {}).get("generation_source") == "graphga_escape"
                }
                recent = [
                    a["canonical_smiles"] for a in earlier[-30:] if a.get("canonical_smiles")
                ]

                def graph_novelty(cid):
                    row = graph_pool[cid]
                    anchors = list(dict.fromkeys([*recent, *parents_for(row)]))
                    return 1 - max_similarity(
                        fp.fingerprint(row["canonical_smiles"]),
                        [fp.fingerprint(smiles) for smiles in anchors if smiles],
                    )

                graphga_reserved = batch.escape(
                    graph_pool.values(), min(graphga_slots, escape_requested),
                    **{**escape_options, "strong_pivot": False, "novelty": graph_novelty},
                )
                graphga_reserved = batch.admit("escape", graphga_reserved)
                graph_keys = {batch.keys[pick["candidate_id"]] for pick in graphga_reserved}
                escape_pool = [
                    row for row in escape_pool if row["candidate_id"] not in graph_pool
                    and batch.keys[row["candidate_id"]] not in graph_keys
                ]
            regular_escape_slots = escape_requested - len(graphga_reserved)
            hop_reserved = batch.escape(escape_pool, regular_escape_slots, **escape_options)
            if qed_plateau_split and regular_escape_slots > 0 and settings.get("qed_scaffold_redesign"):
                regular_families = {batch.keys[pick["candidate_id"]] for pick in hop_reserved[:regular_escape_slots - 1]}
                redesign_probe = batch.escape(
                    [row for row in escape_pool if (row.get("proposal") or {}).get("generation_source") == "scaffold_redesign"
                     and batch.keys[row["candidate_id"]] not in regular_families],
                    1, **{**escape_options, "ceiling": None, "strong_pivot": False},
                )
                if redesign_probe:
                    redesign_probe[0]["reason"] += " | scaffold_redesign_probe"
                    hop_reserved = hop_reserved[:regular_escape_slots - 1] + redesign_probe
            if (
                qed_plateau_split and regular_escape_slots > 0
                and not redesign_probe
                and settings.get("qed_escape_coverage_probe")
                and _qed_escape_near_hit_drought(run_dir, rid)
            ):
                default_families = {batch.keys[pick["candidate_id"]] for pick in hop_reserved}
                probe = batch.escape(
                    (row for row in escape_pool if batch.keys[row["candidate_id"]] not in default_families),
                    1, **{
                        **escape_options, "strong_pivot": False, "ceiling": None,
                        "attempts": [a for a in earlier if a["status"] == "completed" and not a.get("is_synthetic")],
                    },
                    max_scaffold_attempts=2,
                )
                coverage_probe_audit = {"dry_rounds": 5, "candidate_id": None, "displaced_candidate_id": None}
                if probe:
                    displaced = hop_reserved[regular_escape_slots - 1:]
                    coverage_probe_audit.update(
                        candidate_id=probe[0]["candidate_id"],
                        displaced_candidate_id=displaced[0]["candidate_id"] if displaced else None,
                    )
                    probe[0]["reason"] += " | coverage_probe"
                    hop_reserved = hop_reserved[:regular_escape_slots - 1] + probe
            if strong_pivot:
                hop_reserved = batch.admit("escape", hop_reserved)
            hop_reserved = graphga_reserved + hop_reserved
            reserved_ids.update(row["candidate_id"] for row in hop_reserved)
        elif batch is None and campaign_adjustment != "qed_scout" and plateau_escape and escape_budget:
            # High-RSI pivot: widen predicted-f / ChemProp gates so escape seats fill.
            hop_delta_use = hop_max_delta
            other_margin_use = other_margin
            if bool(dock_mix.get("escape_timed_out")):
                try:
                    pivot_delta = float(
                        settings.get("pivot_hop_predicted_f_max_delta", 4.0) or 4.0
                    )
                except (TypeError, ValueError):
                    pivot_delta = 4.0
                hop_delta_use = max(hop_max_delta, pivot_delta)
                other_margin_use = max(other_margin, hop_delta_use)

            n_hop_use = max(0, min(n_hop, escape_budget))
            if n_hop_use:
                hop_pool = [
                    r
                    for r in selection_pool
                    if r.get("candidate_id") not in reserved_ids
                ]
                hop_reserved = _pick_escape_hop_docks(
                    hop_pool,
                    n=n_hop_use,
                    use_predicted_f=use_pred_f,
                    weight=qed_w,
                    run_best_f=best_dock,
                    max_delta_f=hop_delta_use if use_pred_f else None,
                )
                # If hop tools exist but gate emptied them, retry without ceiling.
                if not hop_reserved and use_pred_f:
                    hop_reserved = _pick_escape_hop_docks(
                        hop_pool,
                        n=n_hop_use,
                        use_predicted_f=True,
                        weight=qed_w,
                        run_best_f=best_dock,
                        max_delta_f=None,
                    )
                    for r in hop_reserved:
                        r["reason"] = (
                            str(r.get("reason") or "escape_hop_reserve")
                            + " | gate_relaxed"
                        )
                reserved_ids.update(r["candidate_id"] for r in hop_reserved)

            rem_escape = max(0, escape_budget - len(hop_reserved))
            n_other_use = max(0, min(max(n_other, rem_escape), rem_escape))
            if n_other_use:
                other_pool = [
                    r
                    for r in selection_pool
                    if r.get("candidate_id") not in reserved_ids
                ]
                other_murcko_reserved = _pick_other_murcko_f_docks(
                    other_pool,
                    n=n_other_use,
                    ban_murckos=ban_murckos,
                    run_best_f=best_dock,
                    margin=other_margin_use,
                    weight=qed_w,
                    use_predicted_f=use_pred_f,
                )
                reserved_ids.update(r["candidate_id"] for r in other_murcko_reserved)

            rem_escape = max(
                0, escape_budget - len(hop_reserved) - len(other_murcko_reserved)
            )
            # Always try explore / other-Murcko fill — not only when stance=diversify.
            if rem_escape:
                exp_pool = [
                    r
                    for r in selection_pool
                    if r.get("candidate_id") not in reserved_ids
                ]
                explore_reserved = _pick_other_murcko_f_docks(
                    exp_pool,
                    n=rem_escape,
                    ban_murckos=ban_murckos,
                    run_best_f=best_dock,
                    margin=other_margin_use,
                    weight=qed_w,
                    use_predicted_f=use_pred_f,
                )
                for r in explore_reserved:
                    r["reason"] = r.get("reason", "").replace(
                        "other_murcko_f_reserve",
                        "explore_other_murcko_reserve",
                        1,
                    )
                if len(explore_reserved) < rem_escape:
                    used = {r["candidate_id"] for r in explore_reserved}
                    exp_pool2 = [
                        r
                        for r in exp_pool
                        if r.get("candidate_id") not in used
                        and r.get("candidate_id") not in reserved_ids
                    ]
                    extra = _pick_explore_mode_docks(
                        exp_pool2,
                        n=rem_escape - len(explore_reserved),
                        use_predicted_f=use_pred_f,
                        weight=qed_w,
                        run_best_f=best_dock,
                        max_delta_f=other_margin_use if use_pred_f else None,
                    )
                    explore_reserved = explore_reserved + extra
                reserved_ids.update(r["candidate_id"] for r in explore_reserved)

            # Still short of escape floor → more other-Murcko (never same-family fill).
            rem_escape = max(
                0,
                escape_budget
                - len(hop_reserved)
                - len(other_murcko_reserved)
                - len(explore_reserved),
            )
            if rem_escape:
                fill_pool = [
                    r
                    for r in selection_pool
                    if r.get("candidate_id") not in reserved_ids
                ]
                pred_f_fill_reserved = _pick_other_murcko_f_docks(
                    fill_pool,
                    n=rem_escape,
                    ban_murckos=ban_murckos,
                    run_best_f=best_dock,
                    margin=max(other_margin_use, hop_delta_use),
                    weight=qed_w,
                    use_predicted_f=use_pred_f,
                )
                for r in pred_f_fill_reserved:
                    r["reason"] = r.get("reason", "").replace(
                        "other_murcko_f_reserve",
                        "escape_floor_fill_reserve",
                        1,
                    )
                reserved_ids.update(r["candidate_id"] for r in pred_f_fill_reserved)
        elif batch is None and campaign_adjustment != "qed_scout" and force_hop_docks and after_force:
            # Fallback hop reserve when mix did not open an escape floor.
            n_hop_use = max(0, min(n_hop, after_force))
            if n_hop_use:
                hop_pool = [
                    r
                    for r in selection_pool
                    if r.get("candidate_id") not in reserved_ids
                ]
                hop_reserved = _pick_escape_hop_docks(
                    hop_pool,
                    n=n_hop_use,
                    use_predicted_f=use_pred_f,
                    weight=qed_w,
                )
                reserved_ids.update(r["candidate_id"] for r in hop_reserved)

        protected_escape_unfilled = escape_requested - len(hop_reserved) if strong_pivot else 0
        allocation_limit = limit - protected_escape_unfilled
        after_escape = max(
            0,
            after_force - protected_escape_unfilled
            - len(hop_reserved)
            - len(other_murcko_reserved)
            - len(explore_reserved)
            - len(pred_f_fill_reserved),
        )

        # --- Local SAR on remaining seats (shrunk on plateau) ---
        n_focus_dock = max(0, min(n_focus_dock, after_escape))
        if n_focus_dock:
            focus_smiles, focus_seeds = _load_focus_parent_targets(
                run_dir, config.round_id
            )
            if ban_champ_murcko and archive_champ:
                from strategy_planner.parent_board import strip_banned_scaffold_parents

                focus_smiles, _dropped_champ_focus = strip_banned_scaffold_parents(
                    focus_smiles,
                    ban_keys=None,
                    champ_smiles=archive_champ,
                )
            if focus_smiles or focus_seeds:
                focus_pool = [
                    r
                    for r in selection_pool
                    if r.get("candidate_id") not in reserved_ids
                ]
                focus_reserved = _pick_focus_parent_docks(
                    focus_pool,
                    n=n_focus_dock,
                    focus_parents=focus_smiles,
                    focus_seed_ids=focus_seeds if not ban_champ_murcko else None,
                    use_predicted_f=(display == "f2_qed_pen"),
                    weight=qed_w,
                )
                reserved_ids.update(r["candidate_id"] for r in focus_reserved)
        after_focus = max(0, after_escape - len(focus_reserved))

        if display == "f2_qed_pen" and after_focus:
            underfilled_focus = n_focus_dock > 0 and len(focus_reserved) < max(
                1, n_focus_dock // 2
            )
            if underfilled_focus and not plateau_escape:
                n_near = max(n_near, n_focus_dock - len(focus_reserved))
            n_near_use = max(0, min(n_near, after_focus))
            if n_near_use:
                try:
                    near_margin = float(settings.get("near_miss_f_margin", 1.0))
                except (TypeError, ValueError):
                    near_margin = 1.0
                near_pool = [
                    r
                    for r in selection_pool
                    if r.get("candidate_id") not in reserved_ids
                ]
                # On plateau polish/deepen, keep near-misses on champ Murcko.
                # High-RSI ban: never restrict to (or dock) the leader fortress.
                if plateau_escape and champ_murcko and not ban_champ_murcko:
                    near_pool = [
                        r
                        for r in near_pool
                        if _murcko_of_smiles(_row_smiles(r)) == champ_murcko
                    ]
                elif ban_champ_murcko and champ_murcko:
                    near_pool = [
                        r
                        for r in near_pool
                        if _murcko_of_smiles(_row_smiles(r)) != champ_murcko
                    ]
                near_miss_reserved = _pick_near_miss_f_docks(
                    near_pool,
                    n=n_near_use,
                    run_best_f=best_dock,
                    margin=near_margin,
                    weight=qed_w,
                )
                reserved_ids.update(r["candidate_id"] for r in near_miss_reserved)
        after_near = max(0, after_focus - len(near_miss_reserved))

        if display == "f2_qed_pen" and archive_champ and after_near:
            n_family_use = max(0, min(n_family, after_near))
            if n_family_use:
                try:
                    fam_margin = float(
                        settings.get("champion_family_f_margin", 1.25) or 1.25
                    )
                except (TypeError, ValueError):
                    fam_margin = 1.25
                fam_pool = [
                    r
                    for r in selection_pool
                    if r.get("candidate_id") not in reserved_ids
                ]
                family_reserved = _pick_champion_family_f_docks(
                    fam_pool,
                    n=n_family_use,
                    champion_smiles=archive_champ,
                    run_best_f=best_dock,
                    margin=fam_margin,
                    weight=qed_w,
                )
                reserved_ids.update(r["candidate_id"] for r in family_reserved)
        after_family = max(0, after_near - len(family_reserved))

        if archive_champ and after_family:
            n_champ_dock = max(0, min(n_champ_dock, after_family))
            if n_champ_dock:
                champ_pool = [
                    r
                    for r in selection_pool
                    if r.get("candidate_id") not in reserved_ids
                ]
                champ_reserved = _pick_champion_parent_docks(
                    champ_pool,
                    n=n_champ_dock,
                    champion_smiles=archive_champ,
                    use_predicted_f=(display == "f2_qed_pen"),
                    weight=qed_w,
                )
                reserved_ids.update(r["candidate_id"] for r in champ_reserved)

        # Cap same-Murcko among local reserves so polish cannot refill escape cuts.
        if same_murcko_cap and champ_murcko:
            local_block = (
                focus_reserved
                + near_miss_reserved
                + family_reserved
                + champ_reserved
            )
            trimmed = _enforce_same_murcko_cap(
                local_block,
                scored_by_id=scored_by_id,
                champ_murcko=champ_murcko,
                cap=same_murcko_cap,
            )
            trimmed_ids = {r["candidate_id"] for r in trimmed}
            dropped = [
                r["candidate_id"]
                for r in local_block
                if r["candidate_id"] not in trimmed_ids
            ]
            if dropped:
                reserved_ids -= set(dropped)
                focus_reserved = [
                    r for r in focus_reserved if r["candidate_id"] in trimmed_ids
                ]
                near_miss_reserved = [
                    r
                    for r in near_miss_reserved
                    if r["candidate_id"] in trimmed_ids
                ]
                family_reserved = [
                    r for r in family_reserved if r["candidate_id"] in trimmed_ids
                ]
                champ_reserved = [
                    r for r in champ_reserved if r["candidate_id"] in trimmed_ids
                ]

        after_local = max(
            0,
            after_escape
            - len(focus_reserved)
            - len(near_miss_reserved)
            - len(family_reserved)
            - len(champ_reserved),
        )

        enum_pool = [
            r for r in selection_pool if r.get("candidate_id") not in reserved_ids
        ]
        prefer_enum_parents: set[str] = set()
        if archive_champ and not ban_champ_murcko:
            prefer_enum_parents = {archive_champ}
        enum_reserved = (
            _pick_enum_grow_me_docks(
                enum_pool,
                n=min(n_reserve, after_local),
                prefer_parents=prefer_enum_parents,
            )
            if n_reserve and after_local and campaign_adjustment != "enum_parent_mix"
            else []
        )
        reserved_ids.update(r["candidate_id"] for r in enum_reserved)
        hq_reserved: list[dict] = []
        n_hq = int(settings.get("high_qed_leader_dock_slots") or 0)
        n_hq_brics = int(settings.get("high_qed_brics_dock_slots") or 0)
        if qed_plateau_split:
            n_hq = n_hq_brics = 0
        # Escape/reseed/diversify: drop BRICS high-QED reserved slots so hops aren't crowded out.
        if mcts_escape_like or diversify_escape or plateau_escape:
            n_hq_brics = 0
            if plateau_escape and campaign_adjustment != "qed_scout":
                n_hq = min(n_hq, 1)
        if display == "f2_qed_pen" and (n_hq > 0 or n_hq_brics > 0):
            remaining = max(
                0,
                allocation_limit
                - len(force_starters)
                - len(campaign_reserved)
                - len(focus_action_reserved)
                - len(hop_reserved)
                - len(other_murcko_reserved)
                - len(explore_reserved)
                - len(pred_f_fill_reserved)
                - len(focus_reserved)
                - len(near_miss_reserved)
                - len(family_reserved)
                - len(champ_reserved)
                - len(enum_reserved),
            )
            qed_floor = float(settings.get("qed_niche_floor", 0.70))
            leaders, leader_smiles = _high_qed_leader_ids(prev_dir, qed_floor)
            hq_pool = [
                r for r in selection_pool if r.get("candidate_id") not in reserved_ids
            ]
            try:
                min_sim = float(settings.get("high_qed_min_parent_similarity", 0.6))
            except (TypeError, ValueError):
                min_sim = 0.6
            hq_reserved = _pick_high_qed_leader_docks(
                hq_pool,
                leaders,
                n=min(n_hq, remaining),
                min_parent_similarity=min_sim,
                brics_slots=n_hq_brics,
                leader_smiles_by_id=leader_smiles,
            )
            hq_reserved = hq_reserved[:remaining]
            reserved_ids.update(r["candidate_id"] for r in hq_reserved)
        if batch is not None:
            campaign_purpose = "escape" if campaign_adjustment == "qed_scout" else "develop"
            for purpose, picks in (
                ("seed", [] if seed_admitted_early else force_starters),
                ("develop", focus_action_reserved),
                (campaign_purpose, campaign_reserved),
                ("escape", [] if strong_pivot else hop_reserved),
                ("develop", focus_reserved),
                ("develop", enum_reserved),
                ("develop", hq_reserved),
                ("exploit", near_miss_reserved),
                ("exploit", family_reserved),
                ("exploit", champ_reserved),
            ):
                picks[:] = batch.admit(purpose, picks)

        reserved = (
            force_starters
            + nomination_reserved
            + followup_reserved
            + raw_trial_reserved
            + plateau_enum_reserved
            + qed_followup_reserved
            + campaign_reserved
            + focus_action_reserved
            + hop_reserved
            + other_murcko_reserved
            + explore_reserved
            + pred_f_fill_reserved
            + focus_reserved
            + near_miss_reserved
            + family_reserved
            + champ_reserved
            + enum_reserved
            + hq_reserved
        )
        reserved_ids = {row["candidate_id"] for row in reserved}
        main_limit = max(0, allocation_limit - len(reserved))
        pool = [r for r in selection_pool if r.get("candidate_id") not in reserved_ids]
        if raw_supply_aware:
            main_limit = min(main_limit, batch.available_capacity(pool))
        # Portfolio potency term is raw ChemProp — remap to predicted f so leftover
        # seats don't re-open the high-dock / low-QED plateau trap.
        if display == "f2_qed_pen" and pool:
            remapped: list[dict] = []
            for row in pool:
                if not isinstance(row, dict):
                    continue
                pred_f = _predicted_f(row, weight=qed_w)
                if pred_f is None:
                    remapped.append(row)
                    continue
                pred = row.get("prediction")
                if not isinstance(pred, dict):
                    remapped.append(row)
                    continue
                new_row = dict(row)
                new_pred = dict(pred)
                new_pred["score"] = float(pred_f)
                new_row["prediction"] = new_pred
                remapped.append(new_row)
            pool = remapped

        from dataclasses import replace

        selector = components.selector
        novelty_scale_info: dict = {"scaled": False}
        try:
            scaled_cfg, novelty_scale_info = _rsi_scaled_selection_config(
                selector.config, rsi=int(rsi or 0), settings=settings
            )
            if novelty_scale_info.get("scaled"):
                selector = PortfolioSelector(
                    fingerprint=selector.fingerprinter.spec,
                    config=scaled_cfg,
                    reference=selector.reference,
                    dockability=selector.dockability,
                )
        except Exception:
            novelty_scale_info = {"scaled": False, "error": True}
        if (batch is None and isinstance(selector, PortfolioSelector)
                and escape_decision.active and escape_decision.mode_allocation):
            alloc = ensure_min_explore_allocation(
                escape_decision.mode_allocation,
                total_slots=main_limit,
                min_explore_slots=escape_decision.min_explore_slots,
            )
            base_cfg = selector.config
            quality = escape_decision.mode_quality_top_fraction
            # None → keep baseline selector quality gate; dict overrides (incl. {}).
            if quality is None:
                quality = base_cfg.mode_quality_top_fraction
            try:
                new_cfg = replace(
                    base_cfg,
                    mode_allocation=dict(alloc),
                    mode_quality_top_fraction=quality,
                )
                selector = PortfolioSelector(
                    fingerprint=selector.fingerprinter.spec,
                    config=new_cfg,
                    reference=selector.reference,
                    dockability=selector.dockability,
                )
            except Exception:
                selector = components.selector
        if escape_decision.active and escape_decision.force_rounds_remaining > 0:
            write_force_rounds(run_dir, escape_decision.force_rounds_remaining - 1)
            if int(settings.get("force_escape_rounds") or 0) > 0:
                settings["force_escape_rounds"] = int(settings["force_escape_rounds"]) - 1

        if batch is not None:
            from docking_selection.batch_allocator import ReservedPortfolioSelector

            selector = ReservedPortfolioSelector(selector, batch.counts, scaffold_cap=batch.cap)
        selection, report = _select(selector, pool, main_limit, selection_context)
        raw_backfill = []
        if raw_supply_aware and underlimit_prior_best is not None and len(reserved) + len(selection) < limit:
            from docking_selection.fingerprints import max_similarity

            used = reserved_ids | {pick["candidate_id"] for pick in selection}
            eligible_parents = {cid for cid, (value, _) in measured_parents.items() if value <= underlimit_prior_best + 0.5}
            if raw_trial:
                eligible_parents.discard(raw_trial["candidate_id"])
            anchors = [base_selector.fingerprinter.fingerprint(scored_by_id[cid]["canonical_smiles"])
                       for cid in used]
            extra_pool = [row for row in pool if row["candidate_id"] not in used
                          and _proposal_parent_ids(row.get("proposal")) & eligible_parents
                          and max_similarity(base_selector.fingerprinter.fingerprint(row["canonical_smiles"]), anchors)
                          <= base_selector.config.max_similarity]
            counts = Counter(batch.keys[cid] for cid in used)
            backfill_selector = ReservedPortfolioSelector(base_selector, counts, scaffold_cap=batch.cap + 1)
            raw_backfill, _ = _select(backfill_selector, extra_pool, min(2, limit - len(used)), selection_context)
            for pick in raw_backfill:
                pick["reason"] = f"raw_f2_measured_backfill | {pick['reason']}"
            selection.extend(raw_backfill)
        if report is not None:
            overflow_audit = None
            if qed_plateau_split and settings.get("qed_chemprop_overflow_probes"):
                from docking_selection.overflow_probes import swap_overflow_probes

                selection, overflow_audit = swap_overflow_probes(
                    selection, report, pool=pool, selector=selector, main_limit=main_limit,
                    unused_followup=qed_followup_requested - len(qed_followup_reserved),
                    reserved=[scored_by_id[row["candidate_id"]]["canonical_smiles"] for row in reserved],
                    round_id=rid, prior_best=best_dock,
                )
            # Saved before "selection" completes, so a crash in between simply redoes both.
            extras = {
                "enum_grow_me_reserve": {
                    "n_requested": n_reserve,
                    "n_filled": len(enum_reserved),
                    "candidate_ids": [r["candidate_id"] for r in enum_reserved],
                    "campaign": campaign_info,
                    "prefer_champion": bool(archive_champ),
                },
                "novelty_rsi_scale": novelty_scale_info,
                **escape_report_block(escape_decision),
            }
            if control.get("designer_nomination_pair"):
                extras["designer_nomination_pair"] = nomination_pair
            if overflow_audit is not None:
                extras["chemprop_overflow_probes"] = overflow_audit
            if coverage_probe_audit is not None:
                extras["qed_escape_coverage_probe"] = coverage_probe_audit
            if redesign_probe:
                extras["qed_scaffold_redesign_probe"] = {"candidate_ids": [row["candidate_id"] for row in redesign_probe]}
            if raw_supply_aware:
                extras["raw_f2_supply"] = {
                    "escape_before_supply_cap": uncapped_escape_requested,
                    "escape_after_supply_cap": escape_requested,
                    "backfill_candidate_ids": [pick["candidate_id"] for pick in raw_backfill],
                }
            if qed_plateau_split:
                extras["qed_plateau_followup"] = {
                    "n_requested": qed_followup_requested,
                    "prior_run_best": best_dock,
                    "parents": qed_parents,
                    "tracked_families": qed_tracked_families,
                    "retired_parents": qed_retired_parents,
                    "selected": qed_followup_reserved,
                }
                if high_qed_probe_enabled:
                    extras["qed_plateau_followup"]["high_qed_probe"] = {
                        "n_requested": 1, "candidate_ids": [pick["candidate_id"] for pick in high_qed_probe],
                    }
                if near_hit:
                    extras["qed_plateau_followup"]["near_hit_trial"] = {
                        **near_hit, "selected_candidate_ids": [pick["candidate_id"] for pick in near_hit_probe],
                    }
                if "qed_potency_decision" in meta:
                    extras["qed_plateau_followup"].update(
                        potency_decision=meta["qed_potency_decision"],
                        potency_fallback_parent_id=meta.get("qed_potency_fallback_parent_id"),
                        potency_fallback_tried_ids=meta["qed_potency_fallback_tried_ids"],
                        applied_potency_focus_parent_ids=meta.get("applied_potency_focus_parent_ids", []),
                    )
                if qed_dock_limit:
                    extras["qed_plateau_followup"].update(
                        max_docks_without_gain=qed_dock_limit,
                        docks_since_parent_gain=qed_dock_effort,
                    )
                if settings.get("qed_graphga_escape"):
                    extras["graphga_escape"] = {
                        "n_requested": min(graphga_slots, escape_requested),
                        "prior_run_best": best_dock,
                        "reserved_candidate_ids": [pick["candidate_id"] for pick in graphga_reserved],
                        "candidate_ids": [
                            pick["candidate_id"] for pick in hop_reserved
                            if (scored_by_id[pick["candidate_id"]].get("proposal") or {}).get("generation_source")
                            == "graphga_escape"
                        ],
                        "portfolio_candidate_ids": [
                            pick["candidate_id"] for pick in selection
                            if (scored_by_id[pick["candidate_id"]].get("proposal") or {}).get("generation_source")
                            == "graphga_escape"
                        ],
                    }
            if batch is not None:
                scout_slots = len(campaign_reserved) if campaign_adjustment == "qed_scout" else 0
                extras["batch_allocation"] = {
                    "limit": limit,
                    "scaffold_cap": batch.cap,
                    "escape_requested": min(limit, 8) if campaign_adjustment == "qed_scout" else escape_requested,
                    "escape_filled": len(hop_reserved) + scout_slots,
                    "protected_escape_unfilled": protected_escape_unfilled,
                    "develop_filled": len(nomination_reserved) + len(followup_reserved) + len(raw_trial_reserved) + len(plateau_enum_reserved)
                        + len(qed_followup_reserved)
                        + len(focus_action_reserved) + len(focus_reserved) + len(enum_reserved)
                        + len(hq_reserved) + len(campaign_reserved) + len(raw_backfill) - scout_slots,
                    "exploit_filled": len(near_miss_reserved) + len(family_reserved) + len(champ_reserved),
                    "seed_filled": len(force_starters),
                    "portfolio_requested": main_limit,
                    "portfolio_filled": len(selection) - len(raw_backfill),
                    "reserve_candidates_before_cap": dict(batch.requested),
                    "unfilled": limit - len(reserved) - len(selection),
                    "cap_rejections": dict(batch.rejected),
                }
            if followup_round is not None:
                extras["underlimit_followup"] = {
                    "improvement_round": followup_round,
                    "prior_run_best": underlimit_prior_best,
                    "n_requested": min(2, limit - len(force_starters)),
                    "n_filled": len(followup_reserved),
                    "selected": followup_reserved,
                }
            if raw_trial:
                extras["raw_f2_near_hit_trial"] = {
                    **raw_trial, "selected_candidate_ids": [pick["candidate_id"] for pick in raw_trial_reserved],
                }
            if underlimit_plateau:
                extras["underlimit_plateau_enum"] = {
                    "rsi": rsi,
                    "prior_run_best": underlimit_prior_best,
                    "n_requested": min(2, limit - len(force_starters)),
                    "n_filled": len(plateau_enum_reserved),
                    "selected": plateau_enum_reserved,
                }
            if campaign_adjustment:
                extras["campaign_adjustment"] = {
                    "policy": campaign_adjustment,
                    "n_requested": 8 if campaign_adjustment == "qed_scout" else n_reserve,
                    "n_filled": len(campaign_reserved),
                    "candidate_ids": [row["candidate_id"] for row in campaign_reserved],
                }
            if focus_reserved or focus_action_reserved or n_focus_dock:
                focus_picks = focus_action_reserved + focus_reserved
                extras["focus_parent_reserve"] = {
                    "n_requested": n_focus_dock + len(focus_action_reserved),
                    "n_filled": len(focus_picks),
                    "n_focus_parents": len(set(focus_actions) | set(focus_smiles)),
                    "candidate_ids": [row["candidate_id"] for row in focus_picks],
                    "action_candidate_ids": [
                        row["candidate_id"] for row in focus_action_reserved
                    ],
                }
            if near_miss_reserved:
                extras["near_miss_f_reserve"] = {
                    "n_filled": len(near_miss_reserved),
                    "candidate_ids": [r["candidate_id"] for r in near_miss_reserved],
                }
            if family_reserved:
                extras["champion_family_f_reserve"] = {
                    "n_filled": len(family_reserved),
                    "champion_smiles": archive_champ,
                    "candidate_ids": [r["candidate_id"] for r in family_reserved],
                }
            if champ_reserved or archive_champ:
                extras["champion_parent_reserve"] = {
                    "n_requested": n_champ_dock,
                    "n_filled": len(champ_reserved),
                    "champion_smiles": archive_champ,
                    "candidate_ids": [r["candidate_id"] for r in champ_reserved],
                }
            if (
                hop_reserved
                or other_murcko_reserved
                or explore_reserved
                or pred_f_fill_reserved
                or plateau_escape
                or mcts_escape_like
                or diversify_escape
                or dock_mix_mode != "normal"
            ):
                extras["escape_hop_reserve"] = {
                    "mcts_policy": mcts_pol,
                    "dock_mix_mode": dock_mix_mode,
                    "plateau_escape": plateau_escape,
                    "escape_floor": escape_floor if plateau_escape else 0,
                    "n_near_miss_tight": n_near_miss_tight,
                    "productive_near_miss": bool(dock_mix.get("productive")),
                    "measured_near_best_gain": measured_near_best_gain,
                    "escape_timed_out": bool(dock_mix.get("escape_timed_out")),
                    "ban_champ_murcko": ban_champ_murcko,
                    "n_requested": n_hop,
                    "n_filled": len(hop_reserved),
                    "n_other_murcko": len(other_murcko_reserved),
                    "n_explore_filled": len(explore_reserved),
                    "n_escape_fill": len(pred_f_fill_reserved),
                    "hop_predicted_f_max_delta": hop_max_delta,
                    "other_murcko_f_margin": other_margin,
                    "same_murcko_dock_cap": same_murcko_cap,
                    "champ_murcko": champ_murcko,
                    "local_quotas": {
                        "focus": n_focus_dock,
                        "near": n_near,
                        "family": n_family,
                        "champ": n_champ_dock,
                    },
                    "candidate_ids": [r["candidate_id"] for r in hop_reserved],
                    "other_murcko_ids": [
                        r["candidate_id"] for r in other_murcko_reserved
                    ],
                    "explore_ids": [r["candidate_id"] for r in explore_reserved],
                    "escape_fill_ids": [
                        r["candidate_id"] for r in pred_f_fill_reserved
                    ],
                }
            if other_murcko_reserved:
                extras["other_murcko_f_reserve"] = {
                    "n_filled": len(other_murcko_reserved),
                    "candidate_ids": [
                        r["candidate_id"] for r in other_murcko_reserved
                    ],
                }
            if hq_reserved or n_hq or n_hq_brics:
                n_brics_filled = sum(
                    1 for r in hq_reserved if "brics_experimental" in r.get("reason", "")
                )
                extras["high_qed_leader_reserve"] = {
                    "n_requested": n_hq,
                    "n_brics_requested": n_hq_brics,
                    "n_filled": len(hq_reserved),
                    "n_brics_filled": n_brics_filled,
                    "min_parent_similarity": float(
                        settings.get("high_qed_min_parent_similarity", 0.6) or 0.6
                    ),
                    "candidate_ids": [r["candidate_id"] for r in hq_reserved],
                }
            if anti_grease_info is not None:
                extras["anti_grease"] = anti_grease_info
            if hard_ban_info is not None:
                extras["hard_chemotype_ban"] = hard_ban_info
            if n_ceiling:
                extras["chemprop_ceiling"] = {
                    "threshold": config.chemprop_ceiling_threshold,
                    "n_ceiling": n_ceiling,
                    "batch_cap": batch_cap,
                    "limit": limit,
                }
            report = {**report, **extras}
            store.set_stage(rid, "selection_report", "completed", report)
        if campaign_info.get("active"):
            _notify(
                progress,
                f"Near-threshold campaign: grow_me dock slots "
                f"{campaign_info.get('base_slots')}→{n_reserve} "
                f"(best={best_dock}, RSI={rsi}).",
                kind="selection",
            )
        if dock_mix_mode != "normal":
            n_escape_filled = (
                len(hop_reserved)
                + len(other_murcko_reserved)
                + len(explore_reserved)
                + len(pred_f_fill_reserved)
            )
            timed = " timed_out" if dock_mix.get("escape_timed_out") else ""
            _notify(
                progress,
                f"Dock mix mode={dock_mix_mode}{timed} (RSI={int(rsi or 0)}, "
                f"near_miss_tight={n_near_miss_tight}): "
                f"escape {n_escape_filled}/{escape_floor} "
                f"(hops={len(hop_reserved)}, other_murcko={len(other_murcko_reserved)}); "
                f"local focus/near/family/champ="
                f"{len(focus_reserved)}/{len(near_miss_reserved)}/"
                f"{len(family_reserved)}/{len(champ_reserved)}"
                f"{'; ban_champ' if ban_champ_murcko else ''}.",
                kind="selection",
            )
        if focus_reserved or n_focus_dock:
            _notify(
                progress,
                f"Focus-parent reserve: {len(focus_reserved)}/{n_focus_dock} "
                f"docking slots ({len(focus_smiles)} soft focus parents; "
                f"{main_limit} left for portfolio).",
                kind="selection",
            )
        if champ_reserved:
            _notify(
                progress,
                f"Champion-parent reserve: {len(champ_reserved)}/{n_champ_dock} "
                f"docking slots (archive run-best SAR; {main_limit} left for portfolio).",
                kind="selection",
            )
        if hop_reserved:
            _notify(
                progress,
                f"Escape hop reserve: {len(hop_reserved)}/{n_hop} docking slots "
                f"(mcts_policy={mcts_pol}; {main_limit} left for portfolio).",
                kind="selection",
            )
        if enum_reserved:
            _notify(
                progress,
                f"Enum grow_me reserve: {len(enum_reserved)}/{n_reserve} docking slots "
                f"(champion-prefer + ChemProp; {main_limit} left for portfolio).",
                kind="selection",
            )
        if force_starters:
            _notify(
                progress,
                f"Starter force-dock reserve: {len(force_starters)} seed elite(s).",
                kind="selection",
            )
        if hq_reserved:
            _notify(
                progress,
                f"High-QED leader reserve: {len(hq_reserved)}/{n_hq} docking slots "
                f"(children of high-QED elites/niches).",
                kind="selection",
            )
        if escape_decision.active:
            _notify(
                progress,
                f"Escape budget active ({escape_decision.reason}): "
                f"allocation={escape_decision.mode_allocation} "
                f"force_remaining={max(0, escape_decision.force_rounds_remaining - 1)}.",
                kind="selection",
            )
        return reserved + list(selection)

    selected = stage("selection", choose, label="[4/5] Candidate selection")
    report = store.payload(rid, "selection_report", {})
    if report:
        _notify(progress, f"Selection: {len(report.get('excluded', []))} excluded; {len(selected)} selected.",
                kind="counts", phase="Selection",
                detail=f"{len(report.get('excluded', []))} excluded · {len(selected)} selected")
    by_id = {r["candidate_id"]: r for r in scored}
    # 6. Dock only the validated shortlist, keeping an independent checkpoint per molecule.
    _dock_shortlist(store, rid, config, components, selected, by_id, run_dir, stage, progress)

    attempts = [a for a in store.attempts() if a["round_id"] == rid]
    if (any(a["status"] != "completed" for a in attempts)
            or (baseline_result and baseline_result["status"] != "completed")
            or len(scored) < sum(r["eligible"] for r in rows)):
        return "completed_with_errors"
    if selected:
        return "completed"
    return "budget_exhausted" if store.remaining(config.docking_budget, config.budget_round_id) <= 0 else "no_candidates"


def run_round(config: RoundConfig, components: Components, output_root: str | Path = "runs", *,
              progress: Callable[[str], None] | None = None) -> dict:
    """Execute or resume one configured round and return its summary dictionary.

    Components supply the scientific work; this function owns the run lock,
    state validation, final status, and report generation. An optional progress
    callback receives display-only messages; saved results do not change.
    """
    run_dir = Path(output_root).resolve() / config.run_id
    with run_lock(run_dir), closing(ExperimentStore(run_dir / "state.sqlite")) as store:
        new_experiment = store.db.execute("SELECT 1 FROM run").fetchone() is None
        signatures = components.signatures()
        adjustment_path = run_dir / "campaign_adjustment.json"
        transition = None
        if adjustment_path.is_file():
            adjustment = json.loads(adjustment_path.read_text(encoding="utf-8"))
            if adjustment.get("first_round") == config.round_id:
                transition = adjustment.get("generator_source_transition")
        manifest = store.initialize(config, signatures, generator_source_transition=transition)
        rid = config.round_id
        directory = run_dir / f"round_{rid:03d}"
        directory.mkdir(exist_ok=True)
        old = store.db.execute("SELECT status,summary FROM rounds WHERE id=?", (rid,)).fetchone()
        if old["summary"] and old["status"] not in {"failed", "interrupted"}:
            # Rebuild even deleted exports, without invoking any component.
            _notify(progress, f"Loading saved results: {config.run_id}, round {rid} ({old['status']}).",
                    kind="run", heading="Loading saved results", run_id=config.run_id, round_id=rid, saved=True,
                    seed_baseline=config.dock_seed_baseline)
            _notify(progress, ("No new generation or docking. Configured evaluation may request a cached or new Critic report. "
                               if components.evaluation is not None else
                               "No new LLM calls or docking. Supplemental potency annotations may be added. "
                               if components.potency is not None else "No new LLM calls, scoring, or docking. ")
                    + "API usage and runtime below are from the saved round.")
            if components.potency is not None:
                from .potency import update_predictions
                _notify(progress, "Potency: enriching saved molecules with the configured model; cached predictions are reused.")
                update_predictions(store.db, components.potency, rid)
            summary = export_results(store, config, directory, manifest, old["status"])
            _evaluate_round(store, components, rid, directory, progress)
            return summary
        if new_experiment:
            heading = "New experiment"
        elif old["status"] == "pending":
            heading = "New round"
        else:
            heading = "Resuming unfinished round"
        _notify(progress, f"{heading}: {config.run_id}, round {rid}.", kind="run", heading=heading,
                run_id=config.run_id, round_id=rid, saved=False, seed_baseline=config.dock_seed_baseline)
        if any(c.signature.get("is_synthetic") for c in (components.predictor, components.docker)):
            _notify(progress, "Demo mode: prediction and/or docking scores are synthetic.")
        store.set_round(rid, "running")
        try:
            status = _execute_round(store, config, components, run_dir, directory, progress)
            # Supplementary local descriptors have their own provenance and do not
            # alter the chemistry signature or consume prediction/docking budget.
            from .molecule_metrics import update_metrics
            update_metrics(store.db)
            if components.potency is not None:
                from .potency import update_predictions
                _notify(progress, "Potency: predicting pIC50 for the parent and eligible candidates.")
                update_predictions(store.db, components.potency, rid)
            summary = export_results(store, config, directory, manifest, status)
            store.set_round(rid, status, summary)
            _notify(progress, f"Round finished: {status}.")
        except BaseException as exc:
            # Also record Ctrl+C/SystemExit, then propagate the interruption to the CLI.
            status = "interrupted" if isinstance(exc, (KeyboardInterrupt, SystemExit)) else "failed"
            summary = export_results(store, config, directory, manifest, status, type(exc).__name__)
            store.set_round(rid, status, summary)
            raise
        # Review has its own ledger. A review failure cannot undo scientific completion.
        _evaluate_round(store, components, rid, directory, progress)
        return summary


def _evaluate_round(store, components, rid, directory, progress):
    if components.evaluation is None:
        return
    evaluator = components.evaluation
    eval_started = time.monotonic()
    critic_started = None

    def on_scorecard(report):
        nonlocal critic_started
        elapsed = time.monotonic() - eval_started
        shortlist = report.get("counts", {}).get("candidate_shortlist")
        detail = (f"{shortlist} on Pareto front" if shortlist is not None
                  else "multi-metric scorecard ready")
        _notify(progress, f"Evaluation: finished in {elapsed:.1f}s.",
                kind="stage", stage="evaluation", state="done", seconds=elapsed, detail=detail)
        if evaluator.critic:
            from experiment_memory.trend_critic_packet import should_run_trend_critic

            if should_run_trend_critic(rid, getattr(evaluator, "critic_interval", None)):
                critic_started = time.monotonic()
                _notify(progress, "Critic: investigating results…",
                        kind="stage", stage="critic", state="running",
                        detail="investigation + evaluator")
            else:
                critic_started = time.monotonic()
                _notify(progress, "Critic: skipped (off interval).",
                        kind="stage", stage="critic", state="running",
                        detail="off_interval")

    _notify(progress, "Evaluation: comparing docking, QED and SA; pIC50 remains supporting only.",
            kind="stage", stage="evaluation", state="running", detail="multi-metric scorecard")
    try:
        report = evaluator.run(store.db, rid, directory, on_scorecard=on_scorecard)
    except BaseException as exc:
        # Close whichever review phase was in flight; scientific results already saved.
        stage = "critic" if critic_started is not None else "evaluation"
        started = critic_started if critic_started is not None else eval_started
        status = "interrupted" if isinstance(exc, (KeyboardInterrupt, SystemExit)) else "failed"
        _notify(progress, f"{stage}: {status} ({type(exc).__name__}).",
                kind="stage", stage=stage, state="failed",
                detail=f"{status}: {type(exc).__name__}",
                seconds=time.monotonic() - started)
        raise

    if not evaluator.critic:
        return
    elapsed = time.monotonic() - (critic_started if critic_started is not None else eval_started)
    if report.get("critic_skipped"):
        _notify(
            progress,
            f"Critic: skipped (interval={report.get('critic_interval')}); "
            "scorecard only this round.",
            kind="stage",
            stage="critic",
            state="done",
            seconds=elapsed,
            detail="off_interval",
        )
        return
    if "critic_investigation" in report:
        result = report["critic_investigation"]
        status = result.get("status")
        verdict = result.get("evaluator_assessment")
        detail = f"{status}"
        if verdict is not None:
            detail += f" · audit={verdict}"
        _notify(progress,
                f"Critic: {status}; Evaluator: {verdict}. See critic_investigation_latest.json.",
                kind="stage", stage="critic", state="done", seconds=elapsed, detail=detail)
        return
    status = json.loads((directory / "critic_report.json").read_text())["status"]
    _notify(progress, f"Critic: {status}; see critic_report.md. No automatic next round.",
            kind="stage", stage="critic", state="done", seconds=elapsed, detail=status)
