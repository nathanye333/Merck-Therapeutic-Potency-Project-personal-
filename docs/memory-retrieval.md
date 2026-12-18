# Experiment Memory Retrieval

`src/experiment_memory/` is a read-only module for accessing past experiment results from the existing SQLite database managed by `workflow_controller`.

It helps agents use historical molecule data without creating a new database.

## Features

- `experiment_history()` — Retrieves previous candidates, including SMILES, parent IDs, prediction scores, docking results, and filtering status.
- `children_of()` — Retrieves molecules generated from a specific parent.
- `recent_rounds()` — Retrieves summaries of previous rounds.
- `build_planner_memory_context()` — Converts historical records into a short, bounded context for the Planner.
- `attach_memory_to_planner_request()` — Adds the memory context to the existing PlannerRequest.

All retrieval functions use `before_round` to exclude the current and future rounds. For example, `before_round=5` only retrieves data from rounds 1–4.

## Usage

```python
from workflow_controller.state import ExperimentStore
from experiment_memory import experiment_history, children_of, recent_rounds

store = ExperimentStore("runs/your_run_id/state.sqlite")

try:
    history = experiment_history(store, before_round=5, limit=20)
    children = children_of(store, "seed_01", before_round=5)
    rounds = recent_rounds(store, before_round=5, limit=3)
finally:
    store.close()
```

Use the path to an existing experiment database.

## Planner Integration

Memory can optionally be passed to the Strategy Planner through its existing `optional_trajectory_hint` field.

To enable it, add this field under `planner` in the workflow JSON config:

```json
"use_experiment_memory": true
```

Memory is disabled by default, so the original workflow remains unchanged unless enabled.

If retrieval or attach fails (for example a store read or schema error), the run continues without memory: a warning is emitted and the Planner request is left unchanged. Round 1 and empty histories are also no-ops.

The current prototype:
- Retrieves up to 100 historical records.
- Includes at most 6 records in the legacy candidate note, limited to 1,200 characters; structural evidence has a separate limit below.
- Only uses history from earlier rounds within the same run.
- Keeps all records in SQLite; the limits only apply to the context sent to the Planner.

## Notes

- Memory retrieval does not modify stored data or run additional models.
- Missing scores or metadata remain `None`.
- Hypotheses are stored as original text but are not treated as verified results.
- Chemistry metrics are still available in `docking_analysis.json`.
- Memory currently uses simple round-based selection rather than relevance ranking.
- The harness exposes role-specific context through `planner.use_experiment_memory`,
  `generation.use_designer_memory`, and `evaluation.use_trend_memory`.
- The two-round live smoke preset exercises these integrations. See the
  [smoke test instructions](../README.md#live-smoke-test).

## Testing

Run the Memory tests:

```bash
PYTHONPATH="$PWD/src:$PWD" python -m pytest -q \
  tests/test_experiment_memory.py \
  tests/test_experiment_memory_agent_context.py \
  tests/test_experiment_memory_planner_integration.py
```

All 22 Memory-related tests passed. The full project test suite also passed before the final configuration changes.

## Week 9 Planner structural context

`TrajectoryHint.structure_observations` is optional JSON for the same selected
candidates. It includes `candidate_smiles`, `parent_smiles`, `structural_change`,
`murcko_scaffold`, and `evaluation`, plus identity, round and availability/source
metadata. The existing note and aggregate summaries retain their original limits.
The JSON is capped at 9,000 characters / six rows; each canonical structure is
capped at 256 characters. Oversized structures are omitted whole, never truncated.

Parent structures come only from saved molecule identity records or completed
planning worker/pool/pick bindings. Molecule bindings must predate the child round;
planning bindings may be from that round. All sources must precede `before_round`.
Conflicting or absent bindings yield null. External DOCKSTRING IDs can be resolved
from a saved planning binding; IDs alone or Designer notes are insufficient.

The candidate scaffold uses the same **generic Murcko** convention as lineage
rollups, not arbitrary `scaffold_id` metadata. Empty string means acyclic; null
means unavailable. Exact terminal halogen/methyl/amino edits, relocations and one-CH2 linker
changes are recognized by canonical graph-product comparison. Symmetry-equivalent
sites share a representative; non-unique linker positions are labeled explicitly.
Competing chemical explanations and unsupported chemistry abstain. No chemical effect or causal SAR is inferred.

The actual soft Planner prompt revalidates structures and source-round metadata,
recomputes edits/scaffolds/evaluation labels, and includes only legacy-selected
prior candidates. Names/CXSMILES, whitespace, atom maps, malformed structures and
arbitrary fields are excluded. Valid saved ID–structure bindings remain the trust
boundary; this is not authentication of a tampered database or hint.

Evaluation states separate docked, prediction-only, failed/interrupted evaluation
and missing evidence. Legacy score tokens retain finite completed values and their
signs. Selected rows with no score now survive parsing as missing evidence, and
prediction failures have a constrained `pred_status` token. Structural enrichment
failures preserve the legacy context. `include_candidate_memory=False` removes
both evidence blocks. The Planner system prompt and strategy response are unchanged.

Old hints remain readable. Deploy producer, schema and consumer together because
old schema versions forbid extra fields. For rollback, drop `structure_observations`
from newly saved hints. This addition does not implement Designer/Critic consumers.

Targeted new tests: `tests/test_planner_structure_memory.py`. Historical replay:
`scripts/replay_week9_planner_memory.py ARCHIVE_ROOT OUTPUT` with `PYTHONPATH=src:.`.
Replay reconstructs a temporary ledger from archived artifacts, not an absent
original SQLite database; no LLM, generation or docking call is made.


### Week 9 refinement and matched comparison

The JSON transport now retains computed `edit_details` (site indices and radius-2
local fragments). The soft Planner renders compact per-candidate lines instead of
repeating JSON bookkeeping fields. Indices refer to zero-based RDKit parsing of the
shown canonical SMILES; fragments are neighborhoods, not standalone molecules.
All claims and details are recomputed at the prompt boundary.

`build_soft_llm_messages(..., include_structure_memory=False)` disables only the
new structure block while retaining the original candidate evidence. The existing
candidate-memory switch still removes both. The soft prompt uses complete lineage
IDs up to 256 characters; longer IDs are omitted whole, never partially referenced.
Legacy note formatting remains unchanged. Both comparison arms share this ID fix.

See [week9_structure_comparison.md](week9_structure_comparison.md) for the frozen
R2/R3 experiment, API configuration, exact commands, integrity checks and review
rubric. This is a Planner-only comparison; no downstream performance is implied.
