"""Optional MCTS / UCB search-allocation policy (feature-flagged).

When ``mcts_enabled`` is false, this module is a no-op and the strategist /
LLM planner keep owning tool mix + worker seats.

When true, a UCB1 bandit:
  1. Optionally picks a macro policy (grind / escape / reseed)
  2. Overrides elite local seats and tool ``prefer_parents``

Rails in ``enforce_plan_safety`` still run afterward (incubate, RSI×effort).

Persistence: ``runs/<id>/mcts_tree.json`` (visit counts / values).
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

from strategy_planner.incubate_parents import is_incubate_elite
from strategy_planner.schemas import EliteMolecule, PlannerRequest, PlannerResponse, WorkerPacket
from strategy_planner.tool_lineage import tool_source_of

MCTS_STATE_FILE = "mcts_tree.json"
LOCAL_ACTION = "local"
POLICY_PREFIX = "policy|"
POLICY_GRIND = "grind"
POLICY_ESCAPE = "escape"
POLICY_RESEED = "reseed"
DEFAULT_EXPLORE_C = 1.4
DEFAULT_EXPLORE_RESERVE_FRAC = 0.25
DEFAULT_SOFT_THRESHOLD = -12.5
# When run-best is unknown (round 1), score vs this mid-campaign baseline so
# arms in the −8/−10 band are not all clipped identical against −12.5.
DEFAULT_REWARD_BASELINE = -9.5
DEFAULT_PREFER_K = 8
DEFAULT_ESCAPE_RSI = 3
DEFAULT_RESEED_RSI = 6
# Global stall contributes to macro RSI only after this many rounds, so brief
# near-champion SAR cannot permanently block escape/reseed when run-best is stuck.
DEFAULT_MACRO_GLOBAL_GRACE = 2
NOVELTY_BONUS = 0.5
ESCAPE_LOCAL_CONVERT_FRAC = 0.40
RESEED_EXPLORE_RESERVE_FLOOR = 0.50
# Escape/reseed must land a novel Murcko within this of run-best to earn policy credit.
# 1.0 so near-misses like −9.15 vs −9.37 still credit the escape arm.
ESCAPE_CREDIT_MARGIN = 1.0
ESCAPE_FAIL_PENALTY = 0.75
# Plateau parents within this of run-best are banned from prefer_parents under escape.
ESCAPE_BAN_MARGIN = 0.75
ESCAPE_HOP_MAX_SIM = 0.30
# Hard budget swap: keep this much grind n (floor for deepening landings);
# push the rest to hop tools. Cap dockstring seed pulls so escape cannot
# dump the whole round into dataset retrieval.
ESCAPE_GRIND_N_CAP = 8
RESEED_GRIND_N_CAP = 4
ESCAPE_DOCKSTRING_N_CAP = 6
RESEED_DOCKSTRING_N_CAP = 8
ESCAPE_ENUM_FLOOR = 4  # prefer enum_edits within the grind cap
# BRICS remixes the failed neighborhood; hard-cap under escape so generative
# hops (scaffold_hop / rxn / selfies) actually get the moved budget.
ESCAPE_BRICS_N_CAP = 4
# Sticky escape/reseed episode length (rounds), then forced grind landing.
ESCAPE_STICKY_ROUNDS = 2
ESCAPE_LANDING_COOLDOWN = 1
ESCAPE_LANDING_PREFER_K = 6
# Widen vs credit margin: mid-island hop kids are still worth enum deepening.
ESCAPE_LANDING_DOCK_MARGIN = 2.0
# If run-best RSI stays this high, force escape even when Me/F sites remain.
DEFAULT_CHAMPION_STALL_ESCAPE_RSI = 8
REWARD_LO = -2.0
REWARD_HI = 6.0

# Hop / diversity tools: under escape/reseed, strip prefer_parents.
HOP_TOOLS: frozenset[str] = frozenset(
    {
        "scaffold_hop_retrieve",
        "brics_crossover",
        "brics_replace",
        "rxn_explore",
        "pick_dockstring_seeds",
        "selfies_mutate",
    }
)

# Generative hops that should receive redistributed escape budget.
GENERATIVE_HOP_TOOLS: frozenset[str] = frozenset(
    {
        "scaffold_hop_retrieve",
        "rxn_explore",
        "selfies_mutate",
    }
)

BRICS_TOOLS: frozenset[str] = frozenset({"brics_crossover", "brics_replace"})

# Grind tools that still get prefer_parents under escape (deepen landings).
GRIND_TOOLS: frozenset[str] = frozenset(
    {
        "enum_edits",
        "aza_scan",
        "halo_migrate",
        "mmp_edits",
        "ring_contract",
        "ga_mutate",
    }
)

_PARENT_EQ_RE = re.compile(r"(?:^|\|)parent(?:_a|_b)?=([^|]+)")


def mcts_enabled(settings: dict[str, Any] | None) -> bool:
    if not isinstance(settings, dict):
        return False
    return bool(settings.get("mcts_enabled", False))


def arm_key(parent_smiles: str, action: str) -> str:
    return f"{parent_smiles}|{action}"


def load_mcts_state(run_dir: Path | None) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "nodes": {},
        "version": 2,
        "last_allocation": {},
    }
    if run_dir is None:
        return empty
    path = Path(run_dir) / MCTS_STATE_FILE
    if not path.is_file():
        return empty
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(payload, dict):
        return empty
    payload.setdefault("nodes", {})
    if not isinstance(payload["nodes"], dict):
        payload["nodes"] = {}
    payload["version"] = 2
    payload.setdefault("last_allocation", {})
    return payload


def save_mcts_state(run_dir: Path | None, state: dict[str, Any]) -> None:
    if run_dir is None:
        return
    path = Path(run_dir) / MCTS_STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _clip(value: float, lo: float = REWARD_LO, hi: float = REWARD_HI) -> float:
    return max(lo, min(hi, float(value)))


def dock_reward(dock: float | None, baseline: float) -> float:
    """Higher is better; docking scores are lower-is-better.

    ``baseline`` is typically run-best (or a mid-band fallback like −9.5),
    not the campaign soft_threshold (−12.5), so near-hit parents differentiate.
    """
    if dock is None:
        return 0.0
    try:
        sc = float(dock)
    except (TypeError, ValueError):
        return 0.0
    return _clip(float(baseline) - sc)


def ensure_node(
    nodes: dict[str, Any],
    key: str,
    *,
    prior: float | None = None,
) -> dict[str, Any]:
    raw = nodes.get(key)
    if isinstance(raw, dict) and "n" in raw:
        node = {
            "n": int(raw.get("n") or 0),
            "w": float(raw.get("w") or 0.0),
            "q": float(raw.get("q") or 0.0),
        }
        if node["n"] > 0 and not math.isfinite(node["q"]):
            node["q"] = node["w"] / max(1, node["n"])
        nodes[key] = node
        return node
    p = 0.0 if prior is None else _clip(float(prior))
    node = {"n": 1 if prior is not None else 0, "w": p if prior is not None else 0.0, "q": p}
    nodes[key] = node
    return node


def backup_arm(nodes: dict[str, Any], key: str, reward: float) -> None:
    node = ensure_node(nodes, key)
    r = _clip(reward)
    n = int(node["n"]) + 1
    w = float(node["w"]) + r
    node["n"] = n
    node["w"] = w
    node["q"] = w / n
    nodes[key] = node


def ucb_score(
    node: dict[str, Any] | None,
    *,
    total_n: int,
    explore_c: float,
) -> float:
    if node is None:
        # Unvisited: infinite explore pressure.
        return float("inf")
    n = max(0, int(node.get("n") or 0))
    q = float(node.get("q") or 0.0)
    if n <= 0:
        return float("inf")
    c = max(0.0, float(explore_c))
    return q + c * math.sqrt(math.log(max(total_n, 1) + 1.0) / (n + 1e-9))


def _soft_threshold(request: PlannerRequest, settings: dict[str, Any]) -> float:
    if "soft_threshold" in settings and settings["soft_threshold"] is not None:
        try:
            return float(settings["soft_threshold"])
        except (TypeError, ValueError):
            pass
    obj = getattr(request, "human_objective", None)
    thr = getattr(obj, "soft_threshold", None) if obj is not None else None
    if thr is not None:
        try:
            return float(thr)
        except (TypeError, ValueError):
            pass
    return DEFAULT_SOFT_THRESHOLD


def _run_best(request: PlannerRequest, settings: dict[str, Any]) -> float | None:
    raw = settings.get("run_best")
    if raw is not None:
        try:
            return float(raw)
        except (TypeError, ValueError):
            pass
    sc = getattr(request, "last_scorecard", None)
    if sc is not None and getattr(sc, "best_dock", None) is not None:
        try:
            return float(sc.best_dock)
        except (TypeError, ValueError):
            pass
    digest = getattr(request, "digest", None)
    if digest is not None and getattr(digest, "best_dock_so_far", None) is not None:
        try:
            return float(digest.best_dock_so_far)
        except (TypeError, ValueError):
            pass
    best: float | None = None
    for pool_name in ("elite_pool", "backtrack_pool"):
        for e in list(getattr(request, pool_name, None) or []):
            dock = getattr(e, "dock", None)
            if dock is None:
                continue
            try:
                val = float(dock)
            except (TypeError, ValueError):
                continue
            if best is None or val < best:
                best = val
    return best


def _reward_baseline(request: PlannerRequest, settings: dict[str, Any]) -> float:
    """Prefer run-best; else config fallback (−9.5); never absolute −12.5 alone."""
    run_best = _run_best(request, settings)
    if run_best is not None:
        return float(run_best)
    raw = settings.get("mcts_reward_baseline")
    if raw is None:
        raw = getattr(request, "mcts_reward_baseline", None)
    if raw is not None:
        try:
            return float(raw)
        except (TypeError, ValueError):
            pass
    return DEFAULT_REWARD_BASELINE


def _elite_prior(elite: EliteMolecule, baseline: float) -> float:
    dock = elite.dock if elite.dock is not None else elite.chemprop
    return dock_reward(dock, baseline)


def _seed_id_for_smiles(smiles: str, seed_id: str | None = None) -> str:
    if isinstance(seed_id, str) and seed_id.strip():
        return seed_id.strip()
    digest = hashlib.sha1(smiles.encode("utf-8")).hexdigest()[:10]
    return f"mcts_{digest}"


def _candidate_parents(
    request: PlannerRequest,
) -> list[tuple[str, str, float | None, float | None]]:
    """Return unique (smiles, seed_id, dock, chemprop) candidates."""
    rows: list[tuple[str, str, float | None, float | None]] = []
    seen: set[str] = set()

    def _add(elite: EliteMolecule | None = None, *, smiles: str | None = None, seed_id: str | None = None) -> None:
        if elite is not None:
            smi = elite.smiles
            sid = elite.seed_id
            dock = elite.dock
            chem = elite.chemprop
        else:
            smi = smiles
            sid = seed_id
            dock = None
            chem = None
        if not isinstance(smi, str) or not smi.strip():
            return
        smi = smi.strip()
        if smi in seen:
            return
        seen.add(smi)
        rows.append((smi, _seed_id_for_smiles(smi, sid), dock, chem))

    for e in list(request.elite_pool or []):
        _add(e)
    for e in list(request.backtrack_pool or []):
        _add(e)
    # Incubates are already in elite_pool with incubate labels; keep explicit pass.
    for e in list(request.elite_pool or []):
        if is_incubate_elite(e):
            _add(e)
    niches = getattr(request, "niche_slots", None)
    if niches is not None:
        for slot in list(getattr(niches, "slots", None) or []):
            smi = getattr(slot, "smiles", None)
            sid = getattr(slot, "seed_id", None)
            _add(smiles=smi if isinstance(smi, str) else None, seed_id=sid if isinstance(sid, str) else None)
    return rows


def _prev_round_dir(run_dir: Path | None, round_index: int) -> Path | None:
    if run_dir is None:
        return None
    if int(round_index or 0) <= 1:
        return None
    path = Path(run_dir) / f"round_{int(round_index) - 1:03d}"
    return path if path.is_dir() else None


def _murcko(smiles: str) -> str | None:
    try:
        from rdkit import Chem
        from rdkit.Chem.Scaffolds import MurckoScaffold

        mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            return None
        scaf = MurckoScaffold.GetScaffoldForMol(mol)
        if scaf is None:
            return None
        out = Chem.MolToSmiles(scaf)
        return out if isinstance(out, str) and out else None
    except Exception:
        return None


def _parent_smiles_from_row(row: dict[str, str]) -> list[str]:
    out: list[str] = []
    hyp = row.get("hypothesis") or ""
    if isinstance(hyp, str):
        for match in _PARENT_EQ_RE.finditer(hyp):
            smi = (match.group(1) or "").strip()
            if smi:
                out.append(smi)
    return list(dict.fromkeys(out))


def policy_arm_key(policy: str) -> str:
    return f"{POLICY_PREFIX}{policy}"


def _rounds_since_improvement(request: PlannerRequest, settings: dict[str, Any]) -> int:
    """Global run-best RSI (kept for meta/observability)."""
    raw = settings.get("rounds_since_improvement")
    if raw is not None:
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            pass
    digest = getattr(request, "digest", None)
    if digest is not None and getattr(digest, "rounds_since_improvement", None) is not None:
        try:
            return max(0, int(digest.rounds_since_improvement))
        except (TypeError, ValueError):
            pass
    return 0


def _rounds_since_parent_improvement(request: PlannerRequest, settings: dict[str, Any]) -> int:
    """Parent-relative RSI: rounds since a near-champion child beat its parent.

    Weak-island parent wins outside analysis.parent_rsi_near_margin do not reset it.
    Macro gates use :func:`macro_gate_rsi`, which also blends in global stall.
    """
    raw = settings.get("rounds_since_parent_improvement")
    if raw is not None:
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            pass
    digest = getattr(request, "digest", None)
    if digest is not None and getattr(digest, "rounds_since_parent_improvement", None) is not None:
        try:
            return max(0, int(digest.rounds_since_parent_improvement))
        except (TypeError, ValueError):
            pass
    # Legacy fallback: older digests / tests that only set global RSI.
    return _rounds_since_improvement(request, settings)


def macro_gate_rsi(
    parent_rsi: int,
    global_rsi: int,
    *,
    global_grace: int = DEFAULT_MACRO_GLOBAL_GRACE,
) -> int:
    """RSI used to unlock grind/escape/reseed.

    ``max(parent_rsi, max(0, global_rsi - grace))`` so near-champion parent wins can
    keep grind early, but a long run-best stall still unlocks escape/reseed.
    With grace=2, escape_rsi=3 needs global≥5 (or parent≥3); reseed_rsi=6 needs
    global≥8 (or parent≥6).
    """
    p = max(0, int(parent_rsi))
    g = max(0, int(global_rsi))
    grace = max(0, int(global_grace))
    return max(p, max(0, g - grace))


def _known_murcko_set(request: PlannerRequest, alloc: dict[str, Any] | None = None) -> set[str]:
    known: set[str] = set()
    for pool_name in ("elite_pool", "backtrack_pool"):
        for e in list(getattr(request, pool_name, None) or []):
            smi = getattr(e, "smiles", None)
            if isinstance(smi, str) and smi:
                mk = _murcko(smi)
                if mk:
                    known.add(mk)
    if isinstance(alloc, dict):
        for item in alloc.get("local") or []:
            smi = item if isinstance(item, str) else (item.get("smiles") if isinstance(item, dict) else None)
            if isinstance(smi, str) and smi:
                mk = _murcko(smi)
                if mk:
                    known.add(mk)
        known_list = alloc.get("known_murckos") or []
        if isinstance(known_list, list):
            for mk in known_list:
                if isinstance(mk, str) and mk:
                    known.add(mk)
    return known


def credit_previous_round(
    state: dict[str, Any],
    *,
    prev_dir: Path | None,
    reward_baseline: float,
    known_murckos: set[str] | None = None,
    run_best: float | None = None,
    escape_credit_margin: float | None = None,
) -> int:
    """Backup arms from last_allocation using prev round candidates.csv.

    Escape/reseed policy arms only get a positive backup when a *novel Murcko*
    lands within ``escape_credit_margin`` of ``run_best``; otherwise a penalty
    is applied so empty hops do not dominate UCB.

    Returns number of arm credit events applied.
    """
    alloc = state.get("last_allocation") or {}
    if not isinstance(alloc, dict) or not alloc:
        return 0
    if prev_dir is None:
        return 0
    path = Path(prev_dir) / "candidates.csv"
    if not path.is_file():
        return 0

    nodes = state.setdefault("nodes", {})
    if not isinstance(nodes, dict):
        nodes = {}
        state["nodes"] = nodes

    try:
        credit_margin = float(
            ESCAPE_CREDIT_MARGIN
            if escape_credit_margin is None
            else escape_credit_margin
        )
    except (TypeError, ValueError):
        credit_margin = float(ESCAPE_CREDIT_MARGIN)

    tool_rewards: dict[str, list[float]] = {}
    local_by_parent: dict[str, list[float]] = {}
    local_by_seed: dict[str, list[float]] = {}
    local_by_murcko: dict[str, list[float]] = {}
    docked_rewards: list[float] = []
    novel_competitive_rewards: list[float] = []
    novel_hit = False
    prior_murckos = set(known_murckos or ())
    for mk in alloc.get("known_murckos") or []:
        if isinstance(mk, str) and mk:
            prior_murckos.add(mk)
    for smi in (
        (item if isinstance(item, str) else item.get("smiles"))
        for item in (alloc.get("local") or [])
        if isinstance(item, (str, dict))
    ):
        if isinstance(smi, str) and smi:
            mk = _murcko(smi)
            if mk:
                prior_murckos.add(mk)

    local_alloc = alloc.get("local") or []
    seed_to_smi: dict[str, str] = {}
    local_smiles: set[str] = set()
    if isinstance(local_alloc, list):
        for item in local_alloc:
            if isinstance(item, str):
                local_smiles.add(item)
                continue
            if not isinstance(item, dict):
                continue
            smi = item.get("smiles")
            sid = item.get("seed_id")
            if isinstance(smi, str) and smi:
                local_smiles.add(smi)
                if isinstance(sid, str) and sid:
                    seed_to_smi[sid] = smi

    policy = str(alloc.get("policy") or POLICY_GRIND)
    credit_hop_parents = policy == POLICY_GRIND
    escape_like = policy in {POLICY_ESCAPE, POLICY_RESEED}
    champ = float(run_best) if run_best is not None else float(reward_baseline)

    try:
        with path.open(encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                status = (row.get("docking_status") or "").strip().lower()
                if status != "completed":
                    continue
                try:
                    dock = float(row.get("docking_score"))
                except (TypeError, ValueError):
                    continue
                reward = dock_reward(dock, reward_baseline)
                docked_rewards.append(reward)
                src = tool_source_of(row.get("hypothesis"))
                if src is not None:
                    tool_rewards.setdefault(src, []).append(reward)

                # Local attribution
                parent_id = (row.get("parent_id") or "").strip()
                if parent_id and parent_id in seed_to_smi:
                    local_by_seed.setdefault(seed_to_smi[parent_id], []).append(reward)
                for psmi in _parent_smiles_from_row(row):
                    if psmi in local_smiles:
                        local_by_parent.setdefault(psmi, []).append(reward)
                child = (row.get("canonical_smiles") or row.get("original_smiles") or "").strip()
                if child:
                    child_murcko = _murcko(child)
                    if child_murcko:
                        if local_smiles:
                            local_by_murcko.setdefault(child_murcko, []).append(reward)
                        if child_murcko not in prior_murckos:
                            novel_hit = True
                            # Minimize: competitive if within margin of champion.
                            if dock <= champ + credit_margin:
                                novel_competitive_rewards.append(reward)
    except OSError:
        return 0

    credited = 0
    tools_alloc = alloc.get("tools") or {}
    if isinstance(tools_alloc, dict):
        for tool_name, spec in tools_alloc.items():
            rewards = tool_rewards.get(str(tool_name)) or []
            if not rewards:
                continue
            mean_r = sum(rewards) / len(rewards)
            parents: list[str] = []
            if isinstance(spec, dict):
                raw_parents = spec.get("prefer_parents") or []
                if isinstance(raw_parents, list):
                    parents = [p for p in raw_parents if isinstance(p, str) and p]
            # Escape/reseed: hop tools had no prefer_parents — skip empty parent credit.
            if str(tool_name) in HOP_TOOLS and not credit_hop_parents:
                continue
            for smi in parents:
                backup_arm(nodes, arm_key(smi, str(tool_name)), mean_r)
                credited += 1

    # Local arms
    for smi in local_smiles:
        rewards = list(local_by_parent.get(smi) or [])
        rewards.extend(local_by_seed.get(smi) or [])
        if not rewards:
            mk = _murcko(smi)
            if mk and mk in local_by_murcko:
                rewards = list(local_by_murcko[mk])
        if not rewards:
            continue
        mean_r = sum(rewards) / len(rewards)
        backup_arm(nodes, arm_key(smi, LOCAL_ACTION), mean_r)
        credited += 1

    # Macro policy arm.
    if docked_rewards:
        best_delta = max(docked_rewards)
        if escape_like:
            if novel_competitive_rewards:
                policy_r = max(novel_competitive_rewards) + NOVELTY_BONUS
            else:
                # Novelty alone or mediocre docks must not look like escape wins.
                policy_r = min(0.0, best_delta) - ESCAPE_FAIL_PENALTY
        else:
            policy_r = best_delta + (NOVELTY_BONUS if novel_hit else 0.0)
        backup_arm(nodes, policy_arm_key(policy), policy_r)
        credited += 1

    return credited


def _plateau_ban_set(
    candidates: list[tuple[str, str, float | None, float | None]],
    *,
    run_best: float | None,
    margin: float = ESCAPE_BAN_MARGIN,
) -> tuple[set[str], set[str]]:
    """SMILES + Murckos near the run-best to ban as escape parents."""
    banned_smi: set[str] = set()
    banned_mk: set[str] = set()
    if run_best is None:
        return banned_smi, banned_mk
    champ = float(run_best)
    for smi, _sid, dock, chem in candidates:
        score = dock if dock is not None else chem
        if score is None:
            continue
        try:
            val = float(score)
        except (TypeError, ValueError):
            continue
        if val <= champ + float(margin):
            banned_smi.add(smi)
            mk = _murcko(smi)
            if mk:
                banned_mk.add(mk)
    return banned_smi, banned_mk


def _redistribute_overflow_to_generative(
    overflow: int,
    hop_by_name: dict[str, dict[str, Any]],
    receivers: list[dict[str, Any]],
) -> None:
    """Push clamped hop overflow onto generative hop tools first."""
    if overflow <= 0:
        return
    prefer = [
        hop_by_name[n]
        for n in ("scaffold_hop_retrieve", "rxn_explore", "selfies_mutate")
        if n in hop_by_name
    ]
    others = [
        r
        for r in receivers
        if r["name"] not in BRICS_TOOLS
        and r["name"] != "pick_dockstring_seeds"
        and r not in prefer
    ]
    targets = prefer + others
    if not targets:
        targets = [r for r in receivers if r["name"] not in BRICS_TOOLS]
    if not targets:
        return
    j = 0
    left = int(overflow)
    while left > 0 and targets:
        recv = targets[j % len(targets)]
        recv["n"] = int(recv["n"]) + 1
        recv["enabled"] = True
        left -= 1
        j += 1


def _hard_escape_budget_swap(
    parsed: list[dict[str, Any]],
    *,
    grind_cap: int,
    dockstring_cap: int = ESCAPE_DOCKSTRING_N_CAP,
    enum_floor: int = ESCAPE_ENUM_FLOOR,
    brics_cap: int = ESCAPE_BRICS_N_CAP,
) -> int:
    """Move grind slots onto hop tools, with grind floor + dockstring/BRICS caps.

    Returns n moved from grind → hop (dockstring/BRICS clamps redistribute among
    generative hops and do not count as additional moved).
    """
    hop_rows = [r for r in parsed if r["name"] in HOP_TOOLS]
    grind_rows = [
        r
        for r in parsed
        if r["name"] in GRIND_TOOLS and r["name"] not in {"pose_filter"}
    ]
    if not hop_rows:
        return 0

    cap = max(0, int(grind_cap))
    ds_cap = max(0, int(dockstring_cap))
    br_cap = max(0, int(brics_cap))
    enum_need = max(0, min(int(enum_floor), cap))

    # Ensure grind tools we care about are enabled when we assign floor.
    grind_by_name = {r["name"]: r for r in grind_rows}
    moved = 0
    if grind_rows:
        grind_total = sum(max(0, int(r["n"])) for r in grind_rows)
        excess = grind_total - cap
        if excess > 0:
            remaining_excess = excess
            # Drain non-enum grind first so enum can keep the deepen floor.
            donors = sorted(
                grind_rows,
                key=lambda r: (0 if r["name"] != "enum_edits" else 1, -int(r["n"])),
            )
            for donor in donors:
                if remaining_excess <= 0:
                    break
                take = min(max(0, int(donor["n"])), remaining_excess)
                if take <= 0:
                    continue
                donor["n"] = int(donor["n"]) - take
                remaining_excess -= take
                moved += take

        # Concentrate remaining grind budget onto enum_edits for landing SAR.
        if enum_need > 0:
            enum_row = grind_by_name.get("enum_edits")
            if enum_row is None:
                enum_row = {
                    "name": "enum_edits",
                    "n": 0,
                    "enabled": True,
                    "args": {},
                }
                parsed.append(enum_row)
                grind_rows.append(enum_row)
                grind_by_name["enum_edits"] = enum_row
            enum_row["enabled"] = True
            cur_enum = max(0, int(enum_row["n"]))
            if cur_enum < enum_need:
                need = enum_need - cur_enum
                for donor in sorted(
                    (r for r in grind_rows if r["name"] != "enum_edits"),
                    key=lambda r: int(r["n"]),
                    reverse=True,
                ):
                    if need <= 0:
                        break
                    take = min(max(0, int(donor["n"])), need)
                    if take <= 0:
                        continue
                    donor["n"] = int(donor["n"]) - take
                    enum_row["n"] = int(enum_row["n"]) + take
                    need -= take
            # If still short and we have headroom under cap, just set floor.
            grind_now = sum(max(0, int(r["n"])) for r in grind_rows)
            if int(enum_row["n"]) < enum_need and grind_now < cap:
                bump = min(enum_need - int(enum_row["n"]), cap - grind_now)
                enum_row["n"] = int(enum_row["n"]) + bump

    # Receivers: generative hops first; BRICS/dockstring last and capped.
    priority = [
        "scaffold_hop_retrieve",
        "rxn_explore",
        "selfies_mutate",
        "brics_crossover",
        "brics_replace",
        "pick_dockstring_seeds",
    ]
    hop_by_name = {r["name"]: r for r in hop_rows}
    # Include disabled hop rows so we can enable them.
    for row in parsed:
        if row["name"] in HOP_TOOLS and row["name"] not in hop_by_name:
            hop_by_name[row["name"]] = row
            hop_rows.append(row)
    receivers = [hop_by_name[n] for n in priority if n in hop_by_name]
    receivers.extend(r for r in hop_rows if r not in receivers)
    for r in receivers:
        if r["name"] in {
            "scaffold_hop_retrieve",
            "rxn_explore",
            "selfies_mutate",
            "pick_dockstring_seeds",
        }:
            r["enabled"] = True

    def _at_cap(recv: dict[str, Any]) -> bool:
        name = recv["name"]
        n = int(recv["n"])
        if name == "pick_dockstring_seeds" and n >= ds_cap:
            return True
        if name in BRICS_TOOLS and n >= br_cap:
            return True
        return False

    # Distribute moved slots round-robin, skipping capped remix/retrieval tools.
    if moved > 0 and receivers:
        left = moved
        i = 0
        guard = 0
        while left > 0 and guard < moved * 6 + 10:
            guard += 1
            recv = receivers[i % len(receivers)]
            i += 1
            if _at_cap(recv):
                continue
            recv["n"] = int(recv["n"]) + 1
            left -= 1

    # Always clamp dockstring (strategist may have set a huge n already).
    ds = hop_by_name.get("pick_dockstring_seeds")
    if ds is not None and int(ds["n"]) > ds_cap:
        overflow = int(ds["n"]) - ds_cap
        ds["n"] = ds_cap
        ds["enabled"] = ds_cap > 0
        _redistribute_overflow_to_generative(overflow, hop_by_name, receivers)

    # Clamp BRICS remix tools; strategist often proposes 20–30 which dominates escape.
    for br_name in ("brics_crossover", "brics_replace"):
        br = hop_by_name.get(br_name)
        if br is None or int(br["n"]) <= br_cap:
            continue
        overflow = int(br["n"]) - br_cap
        br["n"] = br_cap
        br["enabled"] = br_cap > 0
        _redistribute_overflow_to_generative(overflow, hop_by_name, receivers)

    return moved


def _total_visits(nodes: dict[str, Any]) -> int:
    total = 0
    for raw in nodes.values():
        if isinstance(raw, dict):
            total += max(0, int(raw.get("n") or 0))
    return total


def _pick_ucb_parents(
    candidates: list[tuple[str, str, float | None, float | None]],
    nodes: dict[str, Any],
    *,
    action: str,
    k: int,
    explore_c: float,
    reward_baseline: float,
    used: set[str] | None = None,
) -> list[tuple[str, str]]:
    """Pick up to k (smiles, seed_id) by UCB without replacement within ``used``."""
    if k <= 0 or not candidates:
        return []
    blocked = set(used or ())
    total_n = max(1, _total_visits(nodes))
    picked: list[tuple[str, str]] = []
    remaining = [c for c in candidates if c[0] not in blocked]
    while len(picked) < k and remaining:
        best_i = 0
        best_score = float("-inf")
        best_tie: tuple[float, str] = (float("inf"), "")
        for i, (smi, _sid, dock, chem) in enumerate(remaining):
            key = arm_key(smi, action)
            prior = dock_reward(dock if dock is not None else chem, reward_baseline)
            node = nodes.get(key)
            if not isinstance(node, dict):
                ensure_node(nodes, key, prior=prior)
                node = nodes[key]
            score = ucb_score(node, total_n=total_n, explore_c=explore_c)
            dock_key = float(dock) if dock is not None else 0.0
            tie = (dock_key, smi)
            if score > best_score or (abs(score - best_score) < 1e-12 and tie < best_tie):
                best_score = score
                best_i = i
                best_tie = tie
        smi, sid, _, _ = remaining.pop(best_i)
        picked.append((smi, sid))
        blocked.add(smi)
    return picked


def _allocate_elite_seats(
    request: PlannerRequest,
    response: PlannerResponse,
    nodes: dict[str, Any],
    candidates: list[tuple[str, str, float | None, float | None]],
    *,
    explore_c: float,
    explore_reserve_frac: float,
    reward_baseline: float,
) -> tuple[list[WorkerPacket], list[dict[str, str]], int]:
    workers = list(response.workers or [])
    local_idxs = [i for i, w in enumerate(workers) if w.mode == "local"]
    n_local = len(local_idxs)
    if n_local == 0 or not candidates:
        return workers, [], 0

    reserve = int(math.floor(n_local * max(0.0, min(1.0, float(explore_reserve_frac)))))
    # Leave at least one untouched when frac>0 and n_local>=2.
    if explore_reserve_frac > 0 and n_local >= 2:
        reserve = max(1, reserve)
    reserve = min(reserve, n_local)
    n_assign = n_local - reserve
    if n_assign <= 0:
        return workers, [], reserve

    # Assign earliest local seats; leave the last ``reserve`` locals untouched.
    assign_idxs = local_idxs[:n_assign]
    picked = _pick_ucb_parents(
        candidates,
        nodes,
        action=LOCAL_ACTION,
        k=n_assign,
        explore_c=explore_c,
        reward_baseline=reward_baseline,
    )
    # Map seed_id/smiles → elite dock/chemprop for packet fields.
    by_smi = {s: (sid, d, c) for s, sid, d, c in candidates}
    elite_assigned: list[dict[str, str]] = []
    new_workers = list(workers)
    for idx, (smi, sid) in zip(assign_idxs, picked):
        old = new_workers[idx]
        _sid, dock, chem = by_smi.get(smi, (sid, None, None))
        seed = _seed_id_for_smiles(smi, _sid)
        updates: dict[str, Any] = {"smiles": smi, "seed_id": seed}
        if dock is not None:
            updates["dock"] = dock
        if chem is not None:
            updates["chemprop"] = chem
        if old.sim_to_parent is None:
            updates["sim_to_parent"] = (0.40, 0.75)
        new_workers[idx] = old.model_copy(update=updates)
        elite_assigned.append({"smiles": smi, "seed_id": seed})
        # Count selection as a soft visit so arms don't stay "inf" forever.
        key = arm_key(smi, LOCAL_ACTION)
        ensure_node(nodes, key, prior=_elite_prior(
            EliteMolecule(seed_id=seed, smiles=smi, dock=dock, chemprop=chem),
            reward_baseline,
        ))
    return new_workers, elite_assigned, reserve


def _budget_as_dict(item: Any) -> dict[str, Any] | None:
    if isinstance(item, dict):
        name = item.get("name")
        if not isinstance(name, str) or not name:
            return None
        args = item.get("args") if isinstance(item.get("args"), dict) else {}
        return {
            "name": name,
            "n": max(0, int(item.get("n") or 0)),
            "enabled": bool(item.get("enabled", True)),
            "args": dict(args),
        }
    name = getattr(item, "name", None)
    if not isinstance(name, str) or not name:
        return None
    args = getattr(item, "args", None)
    return {
        "name": name,
        "n": max(0, int(getattr(item, "n", 0) or 0)),
        "enabled": bool(getattr(item, "enabled", True)),
        "args": dict(args) if isinstance(args, dict) else {},
    }


def _allocate_tool_parents(
    budgets: list[Any],
    nodes: dict[str, Any],
    candidates: list[tuple[str, str, float | None, float | None]],
    *,
    explore_c: float,
    reward_baseline: float,
    prefer_k: int = DEFAULT_PREFER_K,
    clear_hop_prefer: bool = False,
    boost_hop_n: bool = False,
    hard_escape_swap: bool = False,
    grind_n_cap: int = ESCAPE_GRIND_N_CAP,
    dockstring_n_cap: int = ESCAPE_DOCKSTRING_N_CAP,
    brics_n_cap: int = ESCAPE_BRICS_N_CAP,
    ban_prefer_smiles: set[str] | None = None,
    ban_murckos: set[str] | None = None,
    clear_grind_prefer: bool = False,
    prefer_override: dict[str, list[str]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[str]], dict[str, dict[str, Any]], int]:
    """Returns budgets, tool_prefer, tools_alloc, n_budget_moved."""
    parsed: list[dict[str, Any]] = []
    for item in budgets:
        row = _budget_as_dict(item)
        if row is not None:
            parsed.append(row)
    if not parsed:
        return parsed, {}, {}, 0

    n_moved = 0
    if hard_escape_swap:
        n_moved = _hard_escape_budget_swap(
            parsed,
            grind_cap=int(grind_n_cap),
            dockstring_cap=int(dockstring_n_cap),
            brics_cap=int(brics_n_cap),
        )

    banned = set(ban_prefer_smiles or ())
    banned_mk = set(ban_murckos or ())

    def _filter_prefer(prefer: list[str]) -> list[str]:
        out: list[str] = []
        for smi in prefer:
            if not isinstance(smi, str) or not smi:
                continue
            if smi in banned:
                continue
            mk = _murcko(smi)
            if mk and mk in banned_mk:
                continue
            out.append(smi)
        return out

    tool_prefer: dict[str, list[str]] = {}
    tools_alloc: dict[str, dict[str, Any]] = {}

    # Mean UCB per exploitable tool for light n rebalance.
    mean_ucb: dict[str, float] = {}
    total_n = max(1, _total_visits(nodes))
    for row in parsed:
        name = row["name"]
        if not row["enabled"] or row["n"] <= 0:
            # Still record zero-n hop tools after swap for alloc bookkeeping.
            if hard_escape_swap and name in HOP_TOOLS:
                tools_alloc[name] = {"n": int(row["n"]), "prefer_parents": []}
            continue
        row["args"] = dict(row["args"])
        if clear_hop_prefer and name in HOP_TOOLS:
            row["args"].pop("prefer_parents", None)
            row["args"]["prefer_diverse_parents"] = True
            row["args"]["max_similarity_to_leader"] = min(
                float(row["args"].get("max_similarity_to_leader") or ESCAPE_HOP_MAX_SIM),
                ESCAPE_HOP_MAX_SIM,
            )
            tool_prefer[name] = []
            tools_alloc[name] = {"n": int(row["n"]), "prefer_parents": []}
            continue
        if clear_grind_prefer and name in GRIND_TOOLS:
            row["args"].pop("prefer_parents", None)
            tool_prefer[name] = []
            tools_alloc[name] = {"n": int(row["n"]), "prefer_parents": []}
            continue
        if not candidates:
            prefer_existing = (
                list(row["args"].get("prefer_parents") or [])
                if isinstance(row["args"].get("prefer_parents"), list)
                else []
            )
            prefer_existing = _filter_prefer(prefer_existing)
            if prefer_existing:
                row["args"]["prefer_parents"] = prefer_existing
            else:
                row["args"].pop("prefer_parents", None)
            tools_alloc[name] = {"n": int(row["n"]), "prefer_parents": prefer_existing}
            continue
        # Drop plateau candidates from UCB parent picks under escape.
        pool = [
            c
            for c in candidates
            if c[0] not in banned and (_murcko(c[0]) or "") not in banned_mk
        ]
        if not pool:
            pool = list(candidates)
        picked = _pick_ucb_parents(
            pool,
            nodes,
            action=name,
            k=min(prefer_k, len(pool)),
            explore_c=explore_c,
            reward_baseline=reward_baseline,
        )
        prefer = _filter_prefer([s for s, _ in picked])
        # Merge: MCTS prefer first, then any existing (still filtered).
        existing = row["args"].get("prefer_parents")
        if isinstance(existing, list):
            for smi in existing:
                if isinstance(smi, str) and smi and smi not in prefer:
                    prefer.append(smi)
        prefer = _filter_prefer(prefer)[:prefer_k]
        if prefer:
            row["args"]["prefer_parents"] = prefer
        else:
            row["args"].pop("prefer_parents", None)
        tool_prefer[name] = list(prefer)
        tools_alloc[name] = {"n": int(row["n"]), "prefer_parents": list(prefer)}

        scores: list[float] = []
        for smi in prefer:
            node = nodes.get(arm_key(smi, name))
            scores.append(ucb_score(node if isinstance(node, dict) else None, total_n=total_n, explore_c=explore_c))
        if scores:
            finite = [s for s in scores if math.isfinite(s)]
            mean_ucb[name] = (sum(finite) / len(finite)) if finite else 0.0

    # Sync tools_alloc n after any swap mutations.
    for row in parsed:
        name = row["name"]
        if name in tools_alloc:
            tools_alloc[name]["n"] = int(row["n"])
        elif row["enabled"] and int(row["n"]) > 0:
            tools_alloc[name] = {
                "n": int(row["n"]),
                "prefer_parents": list(tool_prefer.get(name) or []),
            }

    if boost_hop_n and not hard_escape_swap:
        # Legacy soft +2 hop / −grind (only when hard swap off).
        hop_rows = [r for r in parsed if r["enabled"] and r["name"] in HOP_TOOLS and r["n"] > 0]
        grind_rows = [
            r for r in parsed
            if r["enabled"] and r["n"] > 0 and (r["name"] in GRIND_TOOLS or r["name"] not in HOP_TOOLS)
            and r["name"] not in {"pose_filter", "pick_dockstring_seeds"}
        ]
        for hop in hop_rows:
            hop["n"] = int(hop["n"]) + 2
            if hop["name"] in tools_alloc:
                tools_alloc[hop["name"]]["n"] = hop["n"]
        donor = max(grind_rows, key=lambda r: r["n"], default=None)
        if donor is not None and hop_rows:
            take = min(int(donor["n"]) - 1, 2 * len(hop_rows))
            if take > 0 and donor["n"] > take:
                donor["n"] = int(donor["n"]) - take
                if donor["name"] in tools_alloc:
                    tools_alloc[donor["name"]]["n"] = donor["n"]

    # Light ±1 rebalance among non-hop generator tools with n>0 (grind path).
    if not clear_hop_prefer:
        adjustable = [
            r for r in parsed
            if r["enabled"] and r["n"] > 0 and r["name"] not in HOP_TOOLS and r["name"] in mean_ucb
        ]
        if len(adjustable) >= 2:
            ranked = sorted(adjustable, key=lambda r: mean_ucb.get(r["name"], 0.0), reverse=True)
            donor = ranked[-1]
            winner = ranked[0]
            if donor["name"] != winner["name"] and donor["n"] >= 2:
                donor["n"] -= 1
                winner["n"] += 1
                if donor["name"] in tools_alloc:
                    tools_alloc[donor["name"]]["n"] = donor["n"]
                if winner["name"] in tools_alloc:
                    tools_alloc[winner["name"]]["n"] = winner["n"]

    # Escape deepen: force grind tools onto prior hop landings when provided.
    if prefer_override:
        by_name = {r["name"]: r for r in parsed}
        for tool_name, parents in prefer_override.items():
            if tool_name not in by_name:
                continue
            prefer = _filter_prefer(
                [s for s in parents if isinstance(s, str) and s]
            )[:prefer_k]
            row = by_name[tool_name]
            row["args"] = dict(row["args"])
            if prefer:
                row["args"]["prefer_parents"] = prefer
            else:
                row["args"].pop("prefer_parents", None)
            tool_prefer[tool_name] = list(prefer)
            tools_alloc[tool_name] = {
                "n": int(row["n"]),
                "prefer_parents": list(prefer),
            }

    return parsed, tool_prefer, tools_alloc, n_moved


def select_macro_policy(
    nodes: dict[str, Any],
    *,
    explore_c: float,
    rsi: int,
    escape_rsi: int,
    reseed_rsi: int,
    macro_enabled: bool,
) -> str:
    """UCB over allowed macro policies; grind only when macro disabled."""
    if not macro_enabled:
        return POLICY_GRIND
    allowed = [POLICY_GRIND]
    if rsi >= int(escape_rsi):
        allowed.append(POLICY_ESCAPE)
    if rsi >= int(reseed_rsi):
        allowed.append(POLICY_RESEED)

    # Cold-start grind with mild positive prior so early rounds stay grind-heavy.
    # Escape/reseed stay unvisited (UCB=inf) until first selection when unlocked.
    if policy_arm_key(POLICY_GRIND) not in nodes:
        ensure_node(nodes, policy_arm_key(POLICY_GRIND), prior=0.5)

    total_n = max(1, _total_visits(nodes))
    best_pol = POLICY_GRIND
    best_score = float("-inf")
    for pol in allowed:
        node = nodes.get(policy_arm_key(pol))
        score = ucb_score(node if isinstance(node, dict) else None, total_n=total_n, explore_c=explore_c)
        if score > best_score or (abs(score - best_score) < 1e-12 and pol < best_pol):
            best_score = score
            best_pol = pol
    # Record a soft visit so the chosen arm does not stay infinitely preferred.
    ensure_node(nodes, policy_arm_key(best_pol), prior=0.0 if best_pol != POLICY_GRIND else 0.5)
    return best_pol


def _arm_escape_landing(
    state: dict[str, Any],
    info: dict[str, Any],
    *,
    cool: int,
    rsi_global: int,
) -> None:
    """Arm grind landing, or mark failed-escape latch when run-best is still stuck."""
    if int(rsi_global) > 0:
        # Episode ended without a new run-best → do not let grind UCB lock in.
        state["escape_failed_latch"] = True
        state["escape_failed_at_rsi"] = int(rsi_global)
        info["escape_failed_latch"] = True
        info["escape_failed_at_rsi"] = int(rsi_global)
        # Skip grind landing while the peak is still stalled.
        state.pop("escape_landing_cooldown", None)
        info["cooldown_armed"] = 0
        info["landing_skipped_failed_escape"] = True
        return
    if cool > 0:
        state["escape_landing_cooldown"] = cool
        info["cooldown_armed"] = cool


def resolve_escape_episode(
    ucb_policy: str,
    state: dict[str, Any],
    *,
    rsi_global: int,
    sticky_rounds: int = ESCAPE_STICKY_ROUNDS,
    landing_cooldown: int = ESCAPE_LANDING_COOLDOWN,
) -> tuple[str, dict[str, Any]]:
    """Stick escape/reseed for a few rounds, then optionally force a grind landing.

    Prevents UCB chatter (escape→grind→escape). A fresh run-best (``rsi_global==0``)
    clears the episode and the failed-escape latch. If an episode ends while the
    run-best is still stalled, set ``escape_failed_latch`` and skip grind landing
    so escape/reseed can continue next round.
    """
    sticky = max(1, int(sticky_rounds))
    cool = max(0, int(landing_cooldown))
    info: dict[str, Any] = {
        "ucb_policy": ucb_policy,
        "sticky_rounds": sticky,
        "landing_cooldown_cfg": cool,
    }

    if int(rsi_global) <= 0:
        state.pop("escape_episode_remaining", None)
        state.pop("escape_episode_policy", None)
        state.pop("escape_landing_cooldown", None)
        state.pop("escape_failed_latch", None)
        state.pop("escape_failed_at_rsi", None)
        info["episode_cleared"] = True
        return ucb_policy, info

    cooldown_left = int(state.get("escape_landing_cooldown") or 0)
    # Failed-escape latch cancels leftover grind landings.
    if cooldown_left > 0 and state.get("escape_failed_latch"):
        state.pop("escape_landing_cooldown", None)
        info["landing_cancelled_by_latch"] = True
        cooldown_left = 0
    if cooldown_left > 0:
        state["escape_landing_cooldown"] = cooldown_left - 1
        if int(state["escape_landing_cooldown"]) <= 0:
            state.pop("escape_landing_cooldown", None)
        info["forced_landing_grind"] = True
        info["cooldown_left_after"] = int(state.get("escape_landing_cooldown") or 0)
        return POLICY_GRIND, info

    remaining = int(state.get("escape_episode_remaining") or 0)
    ep_pol = state.get("escape_episode_policy")
    if remaining > 0 and ep_pol in {POLICY_ESCAPE, POLICY_RESEED}:
        chosen = str(ep_pol)
        # Allow UCB to upgrade escape → reseed mid-episode.
        if ucb_policy == POLICY_RESEED:
            chosen = POLICY_RESEED
            state["escape_episode_policy"] = POLICY_RESEED
        state["escape_episode_remaining"] = remaining - 1
        info["sticky_episode"] = True
        info["episode_policy"] = chosen
        info["episode_remaining_after"] = int(state["escape_episode_remaining"])
        if int(state["escape_episode_remaining"]) <= 0:
            state.pop("escape_episode_remaining", None)
            state.pop("escape_episode_policy", None)
            info["episode_finished"] = True
            _arm_escape_landing(
                state, info, cool=cool, rsi_global=rsi_global
            )
        return chosen, info

    if ucb_policy in {POLICY_ESCAPE, POLICY_RESEED}:
        state["escape_episode_policy"] = ucb_policy
        # Current round counts as the first sticky round.
        left = sticky - 1
        info["sticky_started"] = True
        info["episode_policy"] = ucb_policy
        if left > 0:
            state["escape_episode_remaining"] = left
            info["episode_remaining_after"] = left
        else:
            state.pop("escape_episode_remaining", None)
            state.pop("escape_episode_policy", None)
            info["episode_finished"] = True
            _arm_escape_landing(
                state, info, cool=cool, rsi_global=rsi_global
            )
        return ucb_policy, info

    return ucb_policy, info


def _hop_landing_parents(
    prev_dir: Path | None,
    *,
    run_best: float | None,
    banned_smi: set[str] | None = None,
    banned_mk: set[str] | None = None,
    k: int = ESCAPE_LANDING_PREFER_K,
    dock_margin: float = ESCAPE_LANDING_DOCK_MARGIN,
) -> list[str]:
    """Best prior-round hop children to deepen under escape (enum prefer)."""
    if prev_dir is None or int(k) <= 0:
        return []
    path = Path(prev_dir) / "candidates.csv"
    if not path.is_file():
        return []
    banned = set(banned_smi or ())
    banned_m = set(banned_mk or ())
    ceiling = None
    if run_best is not None:
        try:
            ceiling = float(run_best) + float(dock_margin)
        except (TypeError, ValueError):
            ceiling = None

    scored: list[tuple[float, str]] = []
    try:
        with path.open(encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                status = (row.get("docking_status") or "").strip().lower()
                if status != "completed":
                    continue
                src = tool_source_of(row.get("hypothesis"))
                if src not in HOP_TOOLS:
                    continue
                smi = (row.get("canonical_smiles") or row.get("original_smiles") or "").strip()
                if not smi or smi in banned:
                    continue
                mk = _murcko(smi)
                if mk and mk in banned_m:
                    continue
                try:
                    dock = float(row.get("docking_score"))
                except (TypeError, ValueError):
                    continue
                if ceiling is not None and dock > ceiling:
                    continue
                scored.append((dock, smi))
    except OSError:
        return []

    scored.sort(key=lambda t: (t[0], t[1]))
    out: list[str] = []
    seen: set[str] = set()
    for _, smi in scored:
        if smi in seen:
            continue
        seen.add(smi)
        out.append(smi)
        if len(out) >= int(k):
            break
    return out


def _convert_locals_to_explore(
    workers: list[WorkerPacket],
    request: PlannerRequest,
    *,
    frac: float,
) -> tuple[list[WorkerPacket], int]:
    """Convert a fraction of non-incubate locals to blank explore seats."""
    incubate_smiles = {
        e.smiles for e in (request.elite_pool or []) if is_incubate_elite(e) and e.smiles
    }
    local_idxs = [
        i
        for i, w in enumerate(workers)
        if w.mode == "local" and (not w.smiles or w.smiles not in incubate_smiles)
    ]
    n_local = len(local_idxs)
    if n_local == 0:
        return workers, 0
    n_convert = int(math.ceil(n_local * max(0.0, min(1.0, float(frac)))))
    n_convert = min(n_convert, n_local)
    if n_convert <= 0:
        return workers, 0
    # Convert from the end so UCB-assigned elites (front) are preferred to keep.
    convert_idxs = local_idxs[-n_convert:]
    out = list(workers)
    for idx in convert_idxs:
        old = out[idx]
        out[idx] = old.model_copy(
            update={
                "mode": "explore",
                "smiles": None,
                "seed_id": None,
                "dock": None,
                "chemprop": None,
                "sim_to_parent": None,
            }
        )
    return out, n_convert


def apply_mcts_policy(
    request: PlannerRequest,
    response: PlannerResponse,
    *,
    enabled: bool = False,
    run_dir: Path | None = None,
    settings: dict[str, Any] | None = None,
) -> PlannerResponse:
    """If enabled, macro-policy UCB + parent/tool allocation."""
    if not enabled:
        return response
    if response.stop:
        return response

    settings = settings or {}
    raw_c = settings.get("mcts_explore_c", getattr(request, "mcts_explore_c", DEFAULT_EXPLORE_C))
    explore_c = float(DEFAULT_EXPLORE_C if raw_c is None else raw_c)
    raw_frac = settings.get(
        "mcts_explore_reserve_frac",
        getattr(request, "mcts_explore_reserve_frac", DEFAULT_EXPLORE_RESERVE_FRAC),
    )
    explore_reserve_frac = float(
        DEFAULT_EXPLORE_RESERVE_FRAC if raw_frac is None else raw_frac
    )
    soft_threshold = _soft_threshold(request, settings)
    run_best = _run_best(request, settings)
    reward_baseline = _reward_baseline(request, settings)
    raw_k = settings.get("mcts_prefer_k", DEFAULT_PREFER_K)
    prefer_k = int(DEFAULT_PREFER_K if raw_k is None else raw_k)

    macro_enabled = bool(
        settings.get(
            "mcts_macro_enabled",
            getattr(request, "mcts_macro_enabled", False),
        )
    )
    escape_rsi = int(
        settings.get("mcts_escape_rsi", getattr(request, "mcts_escape_rsi", DEFAULT_ESCAPE_RSI))
        or DEFAULT_ESCAPE_RSI
    )
    reseed_rsi = int(
        settings.get("mcts_reseed_rsi", getattr(request, "mcts_reseed_rsi", DEFAULT_RESEED_RSI))
        or DEFAULT_RESEED_RSI
    )
    rsi_global = _rounds_since_improvement(request, settings)
    rsi_parent = _rounds_since_parent_improvement(request, settings)
    raw_grace = settings.get(
        "mcts_macro_global_grace",
        getattr(request, "mcts_macro_global_grace", DEFAULT_MACRO_GLOBAL_GRACE),
    )
    try:
        macro_grace = int(
            DEFAULT_MACRO_GLOBAL_GRACE if raw_grace is None else raw_grace
        )
    except (TypeError, ValueError):
        macro_grace = DEFAULT_MACRO_GLOBAL_GRACE
    macro_grace = max(0, macro_grace)
    rsi = macro_gate_rsi(rsi_parent, rsi_global, global_grace=macro_grace)

    state = load_mcts_state(run_dir)
    nodes = state.setdefault("nodes", {})
    if not isinstance(nodes, dict):
        nodes = {}
        state["nodes"] = nodes

    known_murckos = _known_murcko_set(request, state.get("last_allocation") if isinstance(state.get("last_allocation"), dict) else None)
    prev_dir = _prev_round_dir(run_dir, int(getattr(request, "round_index", 0) or 0))
    raw_margin = settings.get("mcts_escape_credit_margin", ESCAPE_CREDIT_MARGIN)
    try:
        credit_margin = float(
            ESCAPE_CREDIT_MARGIN if raw_margin is None else raw_margin
        )
    except (TypeError, ValueError):
        credit_margin = float(ESCAPE_CREDIT_MARGIN)
    credited = credit_previous_round(
        state,
        prev_dir=prev_dir,
        reward_baseline=reward_baseline,
        known_murckos=known_murckos,
        run_best=run_best,
        escape_credit_margin=credit_margin,
    )

    # New run-best clears failed-escape lock-in.
    if int(rsi_global) <= 0:
        state.pop("escape_failed_latch", None)
        state.pop("escape_failed_at_rsi", None)

    ucb_policy = select_macro_policy(
        nodes,
        explore_c=explore_c,
        rsi=rsi,
        escape_rsi=escape_rsi,
        reseed_rsi=reseed_rsi,
        macro_enabled=macro_enabled,
    )
    # Peak Me/F exhausted / long stall / failed-escape latch → force escape/reseed.
    deplete_info: dict[str, Any] = {"depleted": False, "forced_escape": False}
    try:
        from strategy_planner.champion_sar import (
            champion_llm_novelty_starved,
            direct_grows_exhausted,
            load_exclude_approx,
            run_best_smiles,
        )

        champ_smi = run_best_smiles(getattr(request, "elite_pool", None))
        exclude_approx = load_exclude_approx(run_dir, prev_dir)
        # Chemistry limits may be absent on request; loose defaults match ablation.
        limits = getattr(request, "chemistry_limits", None) or {}
        if not isinstance(limits, dict):
            limits = {}
        grows_exhausted = direct_grows_exhausted(
            champ_smi,
            exclude_approx,
            max_mw=float(limits.get("max_mw", 2000.0) or 2000.0),
            max_ha=int(limits.get("max_heavy_atoms", 150) or 150),
            max_rot=int(limits.get("max_rotatable_bonds", 50) or 50),
        )
        try:
            deplete_rsi = int(
                settings.get("champion_deplete_escape_rsi", max(2, escape_rsi - 1))
            )
        except (TypeError, ValueError):
            deplete_rsi = max(2, int(escape_rsi) - 1)
        try:
            stall_rsi = int(
                settings.get(
                    "champion_stall_escape_rsi",
                    DEFAULT_CHAMPION_STALL_ESCAPE_RSI,
                )
            )
        except (TypeError, ValueError):
            stall_rsi = DEFAULT_CHAMPION_STALL_ESCAPE_RSI
        depleted = bool(settings.get("champion_deplete_force_escape", True)) and (
            grows_exhausted or int(rsi_global) >= int(stall_rsi)
        )
        fail_latch = bool(
            settings.get("mcts_escape_fail_latch", True)
        ) and bool(state.get("escape_failed_latch"))
        deplete_info = {
            "depleted": depleted,
            "grows_exhausted": grows_exhausted,
            "stall_rsi": stall_rsi,
            "champion_smiles": champ_smi,
            "deplete_escape_rsi": deplete_rsi,
            "n_exclude_approx": len(exclude_approx),
            "forced_escape": False,
            "escape_failed_latch": fail_latch,
            "llm_novelty_starved": champion_llm_novelty_starved(
                prev_dir, champ_smi
            ),
        }
        force_escape = False
        force_reason = None
        if macro_enabled and fail_latch and int(rsi_global) >= int(escape_rsi):
            force_escape = True
            force_reason = "failed_escape_latch"
        elif (
            macro_enabled
            and depleted
            and int(rsi_global) >= int(deplete_rsi)
        ):
            force_escape = True
            force_reason = (
                "grows_exhausted" if grows_exhausted else "champion_stall_rsi"
            )
        if force_escape:
            state.pop("escape_landing_cooldown", None)
            forced = (
                POLICY_RESEED
                if int(rsi_global) >= int(reseed_rsi)
                else POLICY_ESCAPE
            )
            ucb_policy = forced
            deplete_info["forced_escape"] = True
            deplete_info["forced_policy"] = forced
            deplete_info["force_reason"] = force_reason
    except Exception as exc:
        deplete_info = {
            "depleted": False,
            "forced_escape": False,
            "error": type(exc).__name__,
        }

    raw_sticky = settings.get("mcts_escape_sticky_rounds", ESCAPE_STICKY_ROUNDS)
    try:
        sticky_rounds = int(ESCAPE_STICKY_ROUNDS if raw_sticky is None else raw_sticky)
    except (TypeError, ValueError):
        sticky_rounds = ESCAPE_STICKY_ROUNDS
    raw_cool = settings.get("mcts_escape_landing_cooldown", ESCAPE_LANDING_COOLDOWN)
    try:
        landing_cooldown = int(
            ESCAPE_LANDING_COOLDOWN if raw_cool is None else raw_cool
        )
    except (TypeError, ValueError):
        landing_cooldown = ESCAPE_LANDING_COOLDOWN
    # When forcing escape / failed latch, disable grind landing this round.
    if deplete_info.get("forced_escape") or state.get("escape_failed_latch"):
        landing_cooldown = 0
        sticky_rounds = max(sticky_rounds, 3)
    policy, episode_info = resolve_escape_episode(
        ucb_policy,
        state,
        rsi_global=rsi_global,
        sticky_rounds=sticky_rounds,
        landing_cooldown=landing_cooldown,
    )
    # If episode still forced grind via leftover cooldown, override when latch/deplete.
    if (
        deplete_info.get("forced_escape")
        and policy == POLICY_GRIND
        and macro_enabled
    ):
        policy = str(deplete_info.get("forced_policy") or POLICY_ESCAPE)
        state.pop("escape_landing_cooldown", None)
        state["escape_episode_policy"] = policy
        state["escape_episode_remaining"] = max(0, sticky_rounds - 1)
        episode_info = {
            **dict(episode_info),
            "deplete_override_grind": True,
            "episode_policy": policy,
        }
    if policy != ucb_policy:
        ensure_node(
            nodes,
            policy_arm_key(policy),
            prior=0.0 if policy != POLICY_GRIND else 0.5,
        )
    escape_like = policy in {POLICY_ESCAPE, POLICY_RESEED}
    if policy == POLICY_RESEED:
        explore_reserve_frac = max(explore_reserve_frac, RESEED_EXPLORE_RESERVE_FLOOR)

    candidates = _candidate_parents(request)
    banned_smi, banned_mk = (
        _plateau_ban_set(candidates, run_best=run_best)
        if escape_like
        else (set(), set())
    )
    hop_landings = (
        _hop_landing_parents(
            prev_dir,
            run_best=run_best,
            banned_smi=banned_smi,
            banned_mk=banned_mk,
            k=int(
                settings.get("mcts_escape_landing_prefer_k", ESCAPE_LANDING_PREFER_K)
                or ESCAPE_LANDING_PREFER_K
            ),
        )
        if escape_like
        else []
    )
    prefer_override: dict[str, list[str]] | None = None
    if hop_landings:
        prefer_override = {
            "enum_edits": list(hop_landings),
            "mmp_edits": list(hop_landings),
        }
    # Seed priors for candidate × local / known tools.
    for smi, sid, dock, chem in candidates:
        prior = dock_reward(dock if dock is not None else chem, reward_baseline)
        ensure_node(nodes, arm_key(smi, LOCAL_ACTION), prior=prior)

    workers, elite_assigned, reserved_local = _allocate_elite_seats(
        request,
        response,
        nodes,
        candidates,
        explore_c=explore_c,
        explore_reserve_frac=explore_reserve_frac,
        reward_baseline=reward_baseline,
    )

    locals_converted = 0
    novelty_converted = 0
    # Even under grind: if peak LLM seats only produce duplicates, free them.
    if (
        not escape_like
        and deplete_info.get("llm_novelty_starved")
        and deplete_info.get("champion_smiles")
    ):
        champ = str(deplete_info["champion_smiles"])
        kept_champ = False
        refreshed: list[WorkerPacket] = []
        for w in workers:
            if w.mode == "local" and w.smiles == champ:
                # Keep at most one local on the peak; convert the rest to explore.
                if not kept_champ and not deplete_info.get("depleted"):
                    kept_champ = True
                    refreshed.append(
                        w.model_copy(
                            update={
                                "instruction": (
                                    "Peak Me/F neighbors are exhausted or duplicated; "
                                    "propose NOVEL ring/linker/heteroatom edits on this "
                                    "parent (not F/Cl/CF3 copies already tried)."
                                )
                            }
                        )
                    )
                else:
                    refreshed.append(
                        w.model_copy(
                            update={
                                "mode": "explore",
                                "smiles": None,
                                "seed_id": None,
                                "dock": None,
                                "chemprop": None,
                                "sim_to_parent": None,
                                "instruction": (
                                    "Escape explore: invent a NEW Murcko vs the stalled "
                                    "run-best; do not decorate the leader core."
                                ),
                            }
                        )
                    )
                    novelty_converted += 1
            else:
                refreshed.append(w)
        workers = refreshed
        deplete_info["novelty_locals_converted"] = novelty_converted

    if escape_like:
        workers, locals_converted = _convert_locals_to_explore(
            workers, request, frac=ESCAPE_LOCAL_CONVERT_FRAC
        )
        # Under reseed, also blank existing explore/diverse parents for reseed attach.
        if policy == POLICY_RESEED:
            blanked: list[WorkerPacket] = []
            for w in workers:
                if w.mode in {"explore", "diverse"} and w.smiles:
                    blanked.append(
                        w.model_copy(
                            update={
                                "smiles": None,
                                "seed_id": None,
                                "dock": None,
                                "chemprop": None,
                                "sim_to_parent": None,
                            }
                        )
                    )
                else:
                    blanked.append(w)
            workers = blanked
        # Blank local seats whose parents are on the plateau ban list.
        cleaned: list[WorkerPacket] = []
        for w in workers:
            if w.mode == "local" and w.smiles and (
                w.smiles in banned_smi or (_murcko(w.smiles) or "") in banned_mk
            ):
                cleaned.append(
                    w.model_copy(
                        update={
                            "mode": "explore",
                            "smiles": None,
                            "seed_id": None,
                            "dock": None,
                            "chemprop": None,
                            "sim_to_parent": None,
                        }
                    )
                )
                locals_converted += 1
            else:
                cleaned.append(w)
        workers = cleaned

    meta = dict(response.meta or {})
    strategy = dict(meta.get("strategy_decision") or {})
    budgets_in = list(strategy.get("tool_budgets") or [])
    grind_cap = RESEED_GRIND_N_CAP if policy == POLICY_RESEED else ESCAPE_GRIND_N_CAP
    dockstring_cap = (
        RESEED_DOCKSTRING_N_CAP if policy == POLICY_RESEED else ESCAPE_DOCKSTRING_N_CAP
    )
    budgets_out, tool_prefer, tools_alloc, n_budget_moved = _allocate_tool_parents(
        budgets_in,
        nodes,
        candidates,
        explore_c=explore_c,
        reward_baseline=reward_baseline,
        prefer_k=prefer_k,
        clear_hop_prefer=escape_like,
        boost_hop_n=False,
        hard_escape_swap=escape_like,
        grind_n_cap=grind_cap,
        dockstring_n_cap=dockstring_cap,
        brics_n_cap=ESCAPE_BRICS_N_CAP,
        ban_prefer_smiles=banned_smi,
        ban_murckos=banned_mk,
        # Keep grind prefer (filtered by plateau ban) so enum can deepen hop landings.
        clear_grind_prefer=False,
        prefer_override=prefer_override,
    )
    strategy["tool_budgets"] = budgets_out
    if escape_like and banned_mk:
        avoid = list(strategy.get("avoid_lineage_ids") or [])
        for mk in sorted(banned_mk):
            if mk not in avoid:
                avoid.append(mk)
        strategy["avoid_lineage_ids"] = avoid
    strategy.setdefault("source", strategy.get("source") or "strategist")
    strategy["mcts_overlay"] = "ucb_alloc"
    strategy["mcts_policy"] = policy
    meta["strategy_decision"] = strategy
    meta["mcts"] = {
        "enabled": True,
        "status": "ucb_alloc",
        "policy": policy,
        "ucb_policy": ucb_policy,
        "macro_enabled": macro_enabled,
        # Macro gates use blended RSI; keep parent/global for observability.
        "rsi": rsi,
        "rsi_macro": rsi,
        "rsi_parent": rsi_parent,
        "rsi_global": rsi_global,
        "macro_global_grace": macro_grace,
        "hop_prefer_cleared": bool(escape_like),
        "grind_prefer_cleared": False,
        "hard_escape_budget_swap": bool(escape_like),
        "n_budget_moved_to_hop": int(n_budget_moved),
        "dockstring_n_cap": int(dockstring_cap) if escape_like else None,
        "brics_n_cap": int(ESCAPE_BRICS_N_CAP) if escape_like else None,
        "grind_n_cap": int(grind_cap) if escape_like else None,
        "n_banned_plateau_parents": int(len(banned_smi)),
        "n_banned_plateau_murckos": int(len(banned_mk)),
        "n_hop_landing_parents": int(len(hop_landings)),
        "hop_landing_parents": list(hop_landings),
        "escape_episode": dict(episode_info),
        "champion_sar": dict(deplete_info),
        "locals_converted_to_explore": int(locals_converted),
        "n_tree_nodes": len(nodes),
        "n_budgets": len(budgets_out),
        "explore_c": explore_c,
        "dock_leaf_n": int(settings.get("mcts_dock_leaf_n", getattr(request, "mcts_dock_leaf_n", 24)) or 24),
        "explore_reserve_frac": explore_reserve_frac,
        "explore_reserved_local": int(reserved_local),
        "elite_assigned": list(elite_assigned),
        "tool_prefer": {k: list(v) for k, v in tool_prefer.items()},
        "credited_arms": int(credited),
        "soft_threshold": soft_threshold,
        "run_best": run_best,
        "reward_baseline": reward_baseline,
        "n_candidates": len(candidates),
    }

    state["last_allocation"] = {
        "policy": policy,
        "ucb_policy": ucb_policy,
        "local": list(elite_assigned),
        "tools": tools_alloc,
        "known_murckos": sorted(known_murckos),
        "hop_landing_parents": list(hop_landings),
        "escape_episode": dict(episode_info),
    }
    state["last_round_index"] = int(getattr(request, "round_index", 0) or 0)
    state["last_status"] = "ucb_alloc"
    state["last_policy"] = policy
    state["version"] = 2
    save_mcts_state(run_dir, state)

    # Touch round_spec mix counts if workers changed modes.
    round_spec = response.round_spec
    if round_spec is not None and locals_converted > 0:
        local_n = sum(1 for w in workers if w.mode == "local")
        diverse_n = sum(1 for w in workers if w.mode == "diverse")
        explore_n = sum(1 for w in workers if w.mode == "explore")
        round_spec = round_spec.model_copy(
            update={
                "mix": round_spec.mix.model_copy(
                    update={"local": local_n, "diverse": diverse_n, "explore": explore_n}
                )
            }
        )

    return response.model_copy(update={"workers": workers, "meta": meta, "round_spec": round_spec})
