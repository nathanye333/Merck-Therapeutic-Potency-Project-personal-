# Part 4: controller, integration, and state

For the integrated teammate Designer + ChemProp path, see
[team-integration.md](team-integration.md). This guide's `live` and `fixed_live`
examples describe the original XGBoost path; `team` and `team_fixed` select the
new adapters. Existing saved runs should continue to use their original environment.

Part 4 owns execution order, stage checkpoints, budgets, error handling, and saved
results. The chemistry, predictor, selector, generator, and docking backend are
replaceable Python objects. The supplied adapters make the first integration
runnable using the existing Merck week-1 artifacts.

## Read the code

Start with `controller.py`: `run_round()` opens the saved run, handles recovery,
and saves the outcome; `_execute_round()` shows the generation → screening →
prediction → selection → docking sequence. The remaining files have focused roles:

- `state.py`: SQLite checkpoints, docking reservations, run locking, and atomic file writes.
- `reporting.py`: summaries, candidate records, CSV exports, and event logs.
- `contracts.py`: configuration, measurements, and component interfaces.
- `__main__.py`: configuration loading and component wiring.
- `generation.py`: NRP requests, proposal parsing, and cached responses.
- `adapters.py`: chemistry screening, shared fingerprint setup, prediction, selection, and fixed proposals.
- `demo.py`: synthetic scoring and docking used only by the offline demonstration.

The package is now `workflow_controller`; use `python -m workflow_controller`
with your existing config. Configuration, component signatures, and the SQLite
schema are unchanged, so existing saved runs remain compatible.

## Run the offline demonstration

From the repository root, using Python 3.11 or later with RDKit installed:

```bash
python -m workflow_controller --config configs/demo.json
```

On the development Mac, the existing environment is available without installing
anything else:

```bash
../merck-f2-week1/.venv/bin/python -m workflow_controller --config configs/demo.json
```

The demo uses real RDKit validation and fingerprint diversity, fixed proposals,
and explicitly synthetic prediction/docking scores. Its 20-input fixture includes
a duplicate, invalid SMILES, an unsupported atom, and unspecified stereochemistry.
This mode makes no API calls and performs no real docking.

The native integration was also verified using `configs/fixed-live.example.json`:
20 fixed proposals → 16 eligible/scored → 3 successful real F2 docking calls.
The three docking scores were −5.9, −5.7, and −5.6 kcal/mol. All saved SDF poses
were readable. Reopening that run added no docking attempts and changed no native
artifacts. The saved-model adapter also exactly reproduced a recorded notebook
prediction (−9.26988697052002 kcal/mol). See `docs/part4-verification.json` for the
verification snapshot and software/model hashes. This is an integration check
using a fixed proposal fixture, not a fresh LLM generation experiment.

```bash
../merck-f2-week1/.venv/bin/python -m workflow_controller --config configs/fixed-live.example.json
```

Run the same command again to reopen the same round. Completed component calls
are not repeated. Missing CSV/JSON exports are rebuilt from SQLite.

## Run a live F2 round

`configs/live.example.json` requests 20 proposals from the team's NRP model
(`qwen3-small`), scores qualifying proposals with the saved
Morgan XGBoost model, and selects up to 3 molecules for real DOCKSTRING docking.
The seed is a molecule in the week-1 training split; it has not been selected here
using held-out scores. The 200–500 molecular-weight and flexibility limits are
demonstration settings, not agreed project success criteria.

Check the config before running. In particular, set `model_dir` to the directory
containing these existing artifacts:

```text
run_manifest.json
f2_morgan_xgboost.json
molecules_and_splits.csv
```

All config paths are relative to the config file's directory. The supplied path
assumes the week-1 project is a sibling of this repository. The saved model is not
copied or retrained. Its RDKit version and fingerprint dimensions are checked;
the adapter preserves Cleanup → FragmentParent → Uncharger and the recorded
Morgan radius, bit count, and chirality convention.

```bash
../merck-f2-week1/.venv/bin/python -m workflow_controller --config configs/live.example.json
```

A live run needs `NRP_LLM_API_KEY` and a working DOCKSTRING/Open Babel environment.
Enter the NRP key locally in the Git-ignored `.env` file at the repository root:

```dotenv
NRP_LLM_API_KEY=
```

The key name, NRP endpoint, `qwen3-small` model, temperature 0.8, and disabled
thinking setting match `nathan/molecular-designer` and
`molecular-designer-with-chemical-scoring`. This controller adapter uses Chat
Completions and validates the returned JSON locally. It retains Part 4's proposal
schema and one-attempt checkpoint policy. The separate `team` mode connects the
full per-seed Designer/repair workflow and batch ChemProp scoring.

The generation request sends the target, seed structures/properties, screening
limits, and compact previous-round results to `https://ellm.nrp-nautilus.io/v1`.
`docs/live-request-preview.json` contains the prepared first-round NRP request.
It contains no credentials. The recorded `part4_f2_nrp` run generated 20 proposals,
scored 7 eligible molecules, and completed 3 real F2 docking calculations.

Credential order: explicit `--env-file`, otherwise `NRP_LLM_API_KEY` in the process
environment, repository `.env`, then `~/.config/codex/.env`. Dotenv files are parsed
without executing them; only `NRP_LLM_API_KEY` is used. An explicitly
blank key is unconfigured. Keys are never written into config, SQLite, request artifacts, or
logs. The docking subprocess receives a small environment without API keys.

Live generation supports NRP only. The `openai` Python package is retained as
the API client for NRP's compatible endpoint; it sends requests to the NRP URL
above using `NRP_LLM_API_KEY`. No OpenAI service configuration is needed.
The optional older `generation.provider: "nrp"` setting is still accepted so
existing local configs and saved NRP runs keep working. Other providers are rejected.

In the original `live` mode, one round makes at most one generation API attempt, with a 6,000-output-token cap
and a 180-second API timeout. Each docking attempt has a 300-second timeout and
two CPUs by default. All generation prompts/responses and token usage are saved.
The integer `seed` controls docking; it does not guarantee identical LLM output.
Reopening a run reuses its recorded proposals.

If generation fails after a response is saved, `generation_usage` includes NRP's
`finish_reason` (for example, `length` for a truncated response) and model name.
Without a saved completion reason, `finish_reason` is null. This replaces the
older failure-report `response_status` field; successful-run exports are unchanged.

For proposals supplied by Part 3 as a JSON file, use `mode: "fixed_live"`, set
`proposals_file` to that file, and retain the live model/docking configuration.
This performs real prediction and docking without calling an LLM. The supplied
`fixed-live.example.json` lowers the minimum molecular weight to 40 for the small
software-test fixtures and records that setting explicitly. The proposal
format is illustrated in `examples/proposals.json`.

For a fresh experiment, choose a new `run_id` in a copied config, such as
`configs/my-run.local.json` (ignored by Git). Reusing an ID with changed model,
screening, target, or docking settings is rejected. To add a round in the same
run, increment `round_id`; the original total docking budget still applies.

## Interfaces for the team

The executable interface definitions live in `workflow_controller/contracts.py`.
Implement these methods and inject the objects into `Components`:

| Owner | Interface | Output |
| --- | --- | --- |
| Part 3 | `generate(context, workdir)` | `{"proposals": [{"smiles": ..., "parent_id": ..., "hypothesis": ...}], "usage": {...}}` |
| Part 1 | `screen(smiles)` | Canonical SMILES, eligibility, rejection reasons, properties; raise `ValueError` for invalid input |
| Part 1 | `predict(canonical_smiles)` | `Measurement(score, endpoint, units, direction)` |
| Part 1, batch alternative | `predict_many(canonical_smiles_list)` | One `Measurement` per input, in input order; the controller saves the batch before individual checkpoints |
| Part 2 | `select(candidates, limit)` | Candidate IDs and reasons, at most `limit` unique entries |
| Part 2 | `dock(canonical_smiles, workdir)` | A measurement dictionary and artifact paths |
| Part 2 | `recover(canonical_smiles, workdir)` | A saved completed result, or `None`; never start a new calculation |

Each component must expose a JSON-serializable `signature` describing versions,
settings, and artifact hashes relevant to its outputs. These signatures are frozen
in the run manifest. Change a signature when changing component behavior.

```python
from workflow_controller import Components, RoundConfig, run_round

components = Components(generator, chemistry, predictor, selector, docker)
summary = run_round(
    RoundConfig(run_id="team_round_1", max_proposals=20,
                docking_budget=3, docking_batch_size=3),
    components,
    output_root="runs",
)
```

Generation receives target, seeds with stable IDs, a proposal limit, and compact
previous results. Parent IDs must identify a supplied seed or an existing molecule.
Canonical SMILES determine molecule IDs; every submitted proposal remains in the
round history, including invalid proposals and duplicate submissions with their
own hypotheses/parents.

The reference selector sorts by the prediction's declared direction, then greedily
keeps candidates whose pairwise fingerprint similarity does not exceed the config
threshold. It may return fewer than K rather than relax that threshold. Selection
policy belongs to Part 2 and can be replaced. The controller checks the selected
IDs, eligibility, uniqueness, and budget before spending docking slots.

Prediction and docking may have different endpoints and units. They are saved
separately. Scores are never summed into a combined objective. Parent improvement
is calculated only when parent and child have successful docking measurements
under the same run settings; otherwise it is null.

Reference membership means exact standardized-SMILES membership in the supplied
modeling-sample CSV. It is not a claim of novelty against the full dataset or
external chemical literature. Held-out outcome columns are not used for generation
or candidate selection.

## Persistence and recovery

```text
runs/<run_id>/
├── state.sqlite                 # Authoritative run, round, stages, molecules, attempts, events
├── docking/<settings_hash>/     # Request, native logs, result, and poses for each attempt
└── round_001/
    ├── config.json              # Actual round config and component signatures
    ├── generation/              # Live request and response, or a redacted error record
    ├── candidates.json          # Full per-proposal records and nested measurements
    ├── candidates.csv           # Flat scores, rejection reasons, selection, parent links
    ├── docking_results.csv      # Attempt outcomes and artifact paths
    ├── summary.json             # Counts, rates, budget, best candidates, tokens, runtime
    └── events.jsonl             # Stage and attempt events for this round
```

Stage output is checkpointed in SQLite. Predictions are checkpointed per molecule;
docking slots are reserved transactionally before starting native work. Failed or
interrupted docking consumes its slot. Resuming never silently replenishes budget.

If a worker completed before the controller crashed, its matching saved result
and poses are recovered. Without a complete result, the attempt is marked
`interrupted` and is not repeated; pending shortlisted molecules can still run.
An API request with no saved response is an unknown outcome and is not automatically
retried. Inspect the recorded request/error and deliberately choose a new run if
another paid attempt is appropriate. A saved API response can be parsed on resume
without making another request.

The controller uses an OS file lock so two processes cannot run the same experiment
simultaneously. Locks release when the process exits. This implementation targets
macOS/Linux/WSL. A hard operating-system crash may leave a native child process to
be stopped manually; the reserved docking slot prevents a duplicate launch.

States include `completed`, `completed_with_errors`, `no_candidates`,
`budget_exhausted`, `failed`, and `interrupted`. A completed round means the workflow
finished, not that a molecule improved. CLI exit codes are 0 for clean completion,
2 for a completed/empty round needing inspection, 1 for an error, and 130 for an
interruption. Synthetic scores are explicitly labeled in the summary and manifest.

## Checks

```bash
.venv/bin/python -m pytest -q
```

Tests use fake API/docking components and exercise limits, invalid input,
duplicates, lineage, independent score endpoints, selection checks, failures,
request caching, interrupted attempts, saved-result recovery, changed-config
rejection, cross-round budgets, concurrent-run rejection, and export restoration.
RDKit tests exercise canonicalization, validation, and diversity selection.
Tests also cover NRP-only configuration, request/response handling, credential
selection, CSV fields and missing scores, and byte-for-byte restoration of saved exports.

The controller does not implement an autonomous multi-round planner, interpreter
agent, potency-model training, calibrated success thresholds, or scientific
validation of generated molecules. Those can be added after this one-round
integration, using the saved feedback and existing component interfaces.

Implementation references: [Berkeley NRP API guide](https://datadisco.cdss.berkeley.edu/nrp-llm-api/),
[DOCKSTRING](https://github.com/dockstring/dockstring). The original molecular-agent
and F2 notebooks supplied the preprocessing, persistence, and worker patterns.
