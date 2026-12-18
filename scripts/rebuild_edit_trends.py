"""Recompute derived edit-memory labels in a NEW directory; never mutate a run.

Requires confirmation that saved deltas use positive-is-better semantics.
Historical prompts, decisions, and docking results are not replayed or rewritten.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path

from experiment_memory.edit_trends import compute_edit_trends, baseline_source


def recover_provenance(source: Path, rows: list[dict]) -> dict:
    """Enrich only exact (round, candidate) matches; fail closed on contradictions."""
    hashes = {}
    recovered = 0
    by_round = {}
    for row in rows:
        rid = row["round_id"]
        if rid not in by_round:
            path = source / f"round_{rid:03d}" / "docking_analysis.json"
            mapping = {}
            if path.is_file():
                raw = path.read_bytes()
                hashes[str(path.relative_to(source))] = hashlib.sha256(raw).hexdigest()
                for entry in json.loads(raw).get("ranking", []):
                    cid = entry.get("candidate_id")
                    if cid in mapping:
                        raise ValueError(f"duplicate ranking candidate in round {rid}: {cid}")
                    mapping[cid] = entry
            by_round[rid] = mapping
        entry = by_round[rid].get(row["candidate_id"])
        if entry is not None:
            for key in ("parent_id", "score", "parent_improvement"):
                if key in row and row[key] != entry.get(key):
                    raise ValueError(f"ranking/outcome mismatch: round {rid}, {row['candidate_id']}, {key}")
            for key in ("baseline_source", "baseline_score"):
                old, new = row.get(key), entry.get(key)
                if old not in (None, "unknown") and new is not None and old != new:
                    raise ValueError(f"conflicting {key}: round {rid}, {row['candidate_id']}")
                if new is not None:
                    row[key] = baseline_source(new) if key == "baseline_source" else new
            recovered += baseline_source(row.get("baseline_source")) != "unknown"
        row["baseline_source"] = baseline_source(row.get("baseline_source"))
        row.setdefault("baseline_score", None)
    return {"ranking_sha256": hashes, "n_known_source_after_recovery": recovered}


def rebuild(source: Path, destination: Path, *, eps: float = 0.0, window: int = 5, recover_baseline_provenance: bool = False) -> dict:
    source, destination = source.resolve(), destination.resolve()
    if destination.exists() or destination == source or source in destination.parents:
        raise ValueError("destination must be new and outside the source run")
    if not math.isfinite(eps) or eps < 0:
        raise ValueError("eps must be finite and nonnegative")
    if type(window) is not int or window < 1:
        raise ValueError("window must be positive")
    path = source / "edit_outcomes.jsonl"
    raw = path.read_bytes()
    rows = []
    seen = set()
    changed = 0
    for line in raw.decode("utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("each outcome must be an object")
        rid, cid, delta = row.get("round_id"), row.get("candidate_id"), row.get("parent_improvement")
        if type(rid) is not int or rid < 1 or not isinstance(cid, str) or not cid:
            raise ValueError("outcome requires a positive round_id and candidate_id")
        if type(delta) not in (int, float) or not math.isfinite(delta):
            raise ValueError("parent_improvement must be finite")
        key = (rid, cid)
        if key in seen:
            raise ValueError(f"duplicate outcome {key}; resolve before rebuilding")
        seen.add(key)
        corrected = delta > eps
        changed += row.get("improved") is not corrected
        rows.append({**row, "improved": corrected})
    if not rows:
        raise ValueError("no outcomes to rebuild")
    provenance_audit = recover_provenance(source, rows) if recover_baseline_provenance else {}
    last_round = max(row["round_id"] for row in rows)
    for p in source.glob("round_*"):
        if p.is_dir() and p.name[6:].isdigit():
            last_round = max(last_round, int(p.name[6:]))
    # Validate/compute everything before creating any output.
    trends = {rid: compute_edit_trends(rows, before_round=rid + 1, window=window)
              for rid in range(1, last_round + 1)}
    audit = {
        "source": str(source), "source_outcomes_sha256": hashlib.sha256(raw).hexdigest(),
        "sign_contract": "positive_is_better", "eps": eps, "window": window,
        "n_rows": len(rows), "n_changed": changed,
        "recover_baseline_provenance": recover_baseline_provenance, **provenance_audit,
        "scope": "derived memory only; original prompts/decisions/results unchanged",
    }
    destination.mkdir(parents=True, exist_ok=False)
    (destination / "edit_outcomes.jsonl").write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows), encoding="utf-8")
    for rid, value in trends.items():
        folder = destination / f"round_{rid:03d}"
        folder.mkdir()
        (folder / "edit_trends.json").write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    (destination / "edit_trends.json").write_text(json.dumps(trends[last_round], indent=2) + "\n", encoding="utf-8")
    (destination / "rebuild_audit.json").write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
    return audit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--confirm-positive-is-better", action="store_true", required=True)
    parser.add_argument("--eps", type=float, default=0.0)
    parser.add_argument("--window", type=int, default=5)
    parser.add_argument("--recover-baseline-provenance", action="store_true")
    args = parser.parse_args()
    print(json.dumps(rebuild(args.source, args.destination, eps=args.eps, window=args.window, recover_baseline_provenance=args.recover_baseline_provenance), indent=2))


if __name__ == "__main__":
    main()
