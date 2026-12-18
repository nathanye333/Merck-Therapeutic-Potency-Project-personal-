# Run the integrated team workflow

The integration merges `molecular-designer-with-chemical-scoring` (which already
contains `chemical_scoring` and `nathan/molecular-designer`) into the controller.
The team modules now run through the same SQLite state, selection, docking budget,
and reporting code as the original Part 4 implementation.

```text
workflow_controller.run_round
  → TeamGenerator → molecular_designer.run_designer_for_seed
  → TeamChemistry → chemistry_scoring preprocessing and filters
  → ChempropPredictor → chemistry_scoring.score_candidates_with_chemprop
  → DiverseSelector → DockstringDocker
  → SQLite checkpoints + JSON/CSV exports
```

The default ranking/diversity and DOCKSTRING adapters are the Part 4 references.
The Part 2 implementation (portfolio candidate selection with search-mode quotas,
a DOCKSTRING dockability pre-flight, post-docking ranking and elite archive, and
DOCKSTRING dataset seeds/thresholds/baselines) is opt-in via the `selection`,
`dockstring_dataset`, and `analysis` config blocks. The multi-round driver uses
the Strategy Planner to assign Designer workers and can use prior Critic
feedback when the config enables it. See [selection and docking](selection-docking.md)
and the [live smoke test](../README.md#live-smoke-test).

## Install

From the repository root, use Python 3.12 on macOS, Linux, or WSL to match the
validated team environment:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pip check
python -m pytest -q
```

All project packages are installed by the same `pyproject.toml`. An editable
installation makes them available without setting `PYTHONPATH`.
`requirements.txt` includes scoring, docking, pIC50, and test dependencies, with
runtime pins matching the validated model bundles. Model weights, evidence data,
and `NRP_LLM_API_KEY` must still be supplied separately; see the
[team setup commands](../README.md#local-setup).

Live NRP tests are excluded by default. The LangGraph adapter test requires the
optional `langgraph` extra. A trained-model test skips when its model is absent.
To check the actual ChemProp CLI with temporary untrained fixture weights:

```bash
python -m pytest -q -m native tests/test_native_scoring.py
```

These native checks make no API calls and do not measure F2 model quality.

## Supply the trained model

The checkpoint is not versioned in the teammate branch. Obtain it and its training
feature definition from the model owner. Put the checkpoint and metadata under
the ignored `models/` directory, or configure their existing paths.

The upstream descriptor implementation explicitly says its ten features were
**inferred from checkpoint statistics**. Matching the number of descriptors alone
does not establish the correct feature order or preprocessing. Ask the model owner
to confirm the names/order and RDKit/ChemProp versions from the training artifacts.
If the training features differ, update `chemistry_scoring/descriptors.py` from that
source before proceeding.

Use `configs/chemprop-metadata.example.json` as the metadata shape. Replace every
placeholder using the training evidence and save as `models/chemprop_f2_metadata.json`.
`descriptor_names` must be the ordered training feature names, or `[]` for a model
confirmed to use no extra descriptors. The template is deliberately incomplete.
`training_reference` identifies the training code commit or artifact documenting
the feature definition. The version fields identify the validated inference
environment. If training versions were not supplied, keep that fact explicit and
verify the local environment against predictions bundled with the model before
recording its versions; save the comparison evidence in the model metadata.
Calculate `model_sha256` with:

```bash
shasum -a 256 models/chemprop_f2_full_cluster.ckpt
```

The adapter checks the model hash, feature order and dimensions, runtime versions,
and endpoint metadata **before any NRP request**. These checks establish a declared
training/inference contract; predictive accuracy still requires model evaluation.

### Downloaded ten-epoch model

The `chemprop_f2_model_10ep.zip` package contains `model_0/best.pt`, its training
configuration, and 5,000 reference predictions. Its graph embedding and predictor
input both have dimension 300, and it uses **no extra descriptors**. It can be used
with `descriptor_names: []`; the inferred ten-feature list does not apply to this
model. Keep the exported filename rather than renaming it to the older checkpoint.

The local `configs/team.local.json` points to this extracted model and its generated
`controller-metadata.json`. Compatibility was checked on 32 evenly spaced reference
rows, with a maximum absolute prediction difference of approximately `1e-6`.
The archive does not record the original ChemProp/RDKit versions; local versions
are recorded as validated inference versions, with training versions left unknown.
The comparison is saved in `models/chemprop_f2_model_10ep/runtime-validation.json`.

The downloaded model was then used in the real `team_f2_smoke_repair` round:
4 NRP proposals → 4 ChemProp predictions → 1 successful DOCKSTRING attempt
(−7.6 kcal/mol). The selected molecule's predicted score was −7.802893 kcal/mol.
The saved pose was readable, and resuming reproduced all six exports without
another API, prediction, or docking call. See `team-integration-verification.json`.
The local config permits one repair (at most two calls per seed); this successful
round needed only one call. The earlier one-attempt `team_f2_smoke` run is retained
with its failed-generation status and cost record.

With the already configured local checkout, run:

```bash
.venv/bin/python -m workflow_controller --config configs/team.local.json
```

This reopens the verified round. Set a new `round.run_id` in the local config for
a fresh experiment. Checkpoints, metadata, credentials, and generated runs remain
local and ignored by Git.

## Run one small round

Keep `NRP_LLM_API_KEY` in your local ignored `.env`, process environment, or shared
`~/.config/codex/.env`. You may also pass `--env-file /path/to/your/.env`.
Only that named key is read, and files are parsed without shell execution or
exporting their other values. An explicitly blank key stops fallback.

```bash
cp configs/team.example.json configs/team.local.json
# Edit model_path and metadata_path in the local config if needed.
.venv/bin/python -m workflow_controller --config configs/team.local.json
```

The example requests **four proposals from one seed**, makes at most **one NRP
attempt**, and permits **one real docking attempt**. It scores with ChemProp, not
the older XGBoost model. All paths are relative to the configuration file.
The model and docking dependencies are checked before generation starts.

Results appear in `runs/team_f2_smoke/round_001/`. Rerun the same command to resume.
Choose a new `run_id` when changing the model, filters, component source code, or
generation settings. Do not reuse the earlier `part4_f2_nrp` ID for team mode:
the canonicalization rules and prediction model differ.

For a supplied proposal file, set `mode` to `team_fixed`, add `proposals_file`, and
use the `{smiles, parent_id, hypothesis}` format in `examples/proposals.json`.
This still uses ChemProp and DOCKSTRING but makes no NRP calls. For a fully offline
demonstration with synthetic prediction/docking, the original command remains:

```bash
.venv/bin/python -m workflow_controller --config configs/demo.json
```

## Execution and recovery

### Enable Part 2 selection and analysis

For the offline demonstration with real chemistry and synthetic prediction/docking:

```bash
.venv/bin/python -m workflow_controller --config configs/demo-selection.json
```

For a small live round with the downloaded ten-epoch model and its validated local
metadata described above:

```bash
cp configs/team-selection.example.json configs/team-selection.local.json
.venv/bin/python -m workflow_controller --config configs/team-selection.local.json
```

This separate config requests four proposals, allows at most two NRP attempts
(including one repair), and permits one real docking attempt. It uses a new run ID
and enables `PortfolioSelector`, dockability checks, and saved-result analysis.
Check the model and metadata paths if your files are elsewhere. The original
`team.local.json` continues to use the original selector.

The small example does not require the DOCKSTRING dataset: novelty is not assessed,
and the elite archive contains the diverse top results without a score cutoff.
It uses one search mode, so it does not configure mixed-mode quotas. To observe
diversity across multiple selected molecules, increase both docking limits in a
new experiment. The advanced `selection.example.json` additionally requires a
local dataset and configured model paths; see [Part 2 details](selection-docking.md).

Analysis adds `docking_analysis.json`, `docking_ranking.csv`, and `elites.json` to
the round directory. It derives these from the saved ledger; it makes no LLM,
prediction, or docking calls. Repeating the command rebuilds these reports after
loading the saved round. Changing selection settings requires a new `run_id`;
analysis-only settings can change when reinterpreting existing results.

### Terminal progress

The default CLI uses a compact terminal dashboard on stderr. In an interactive
terminal the progress panel updates in place, with aligned stage names, status
markers, details, and elapsed times. Separate result and usage cards show the
matched prediction/docking scores and budget. Narrow terminals wrap the cards;
redirected output uses ordinary progress lines without cursor controls.

```text
NEW EXPERIMENT  team_f2_selection_smoke · Round 1

✓ Generation  4 proposals · 1 new NRP request(s)
✓ Chemistry   4 valid · 0 duplicates
✓ Scoring     4 scored · 0 failed
✓ Selection   1 excluded · 1 selected
✓ Docking     1 succeeded · 0 failed
✓ Analysis    3 reports saved

COMPLETED
4 proposed → 4 valid → 4 scored → 1 docked

BEST DOCKED THIS ROUND
Predicted score   -8.191 kcal/mol
Docking score     -8.400 kcal/mol

USAGE
LLM requests · round   1
Tokens · round         1,326
Docking budget · run   1 / 1 used · 0 remaining
```

This abbreviated example uses the completed live selection smoke run. Its top
prediction was excluded by the 3D embedding check; the result card pairs the
docked molecule with **its own** prediction. The selection note explains that
exclusion when the analysis report is available.

Routine ChemProp, Python, and subprocess diagnostics go to a separate
`round_NNN/logs/workflow-*.log` per invocation in compact mode; the path is printed
when the log has content. Errors and failure counts remain visible. Setup failures
keep their diagnostic log in the temporary directory if no run directory is known.
Docking's own worker logs remain beside its saved poses.

```bash
# Default: compact dashboard, plus saved JSON/CSV files
.venv/bin/python -m workflow_controller --config configs/team-selection.local.json

# Troubleshooting: detailed stage messages and raw library output in the terminal
.venv/bin/python -m workflow_controller --config configs/team-selection.local.json --verbose

# Automation: exactly the summary JSON on stdout
.venv/bin/python -m workflow_controller --config configs/team-selection.local.json --json
```

`--verbose` and `--json` are mutually exclusive. The default no longer prints the
full JSON to the terminal; `summary.json` and the other scientific exports retain
their formats. Colors are automatic on supported terminals and respect `NO_COLOR`.

Rerunning a finished round instead says `LOADING SAVED RESULTS` and explicitly
states that no new LLM, scoring, or docking calls are made. API usage and
`compute_seconds_recorded` in the JSON remain the saved round's totals. The console
attempt count measures newly recorded NRP requests in the current invocation,
including failed attempts; replaying a saved response does not increase it.
Unfinished rounds say `Resuming unfinished round` and identify reused stages or
recovered docking attempts. Fixed-proposal and synthetic demo runs are labeled.
Python callers remain silent unless they pass `progress=print` to `run_round`.
With analysis enabled, an Analysis row follows docking and reports the saved files.
The controller remains deterministic;
these reports are inputs for future Planner/Critic agents, not LLM interpretations.

### Generate another batch from the terminal

After a successful run or loading saved results, an interactive terminal offers:

```text
NEXT ACTION
[n] Generate another batch
[Enter] Exit

Same seeds and settings · up to 4 proposals
NRP LLM: qwen3-small · up to 2 new request(s)
New run budget: 1 docking attempt(s) · up to 1 this round
Fresh run ID · round 1 · earlier results are kept

Your choice [Enter to exit]:
```

Type `n` then Enter to launch a separate experiment through generation, scoring,
selection, docking, and analysis. Each choice starts new NRP requests in live/team
mode and gets its own full configured docking budget. The seed molecules and
settings stay the same; the JSON config and previous experiments remain unchanged.
This is independent sampling, not a feedback-driven optimization round. Molecules
can repeat across experiments because deduplication is scoped to a run.
Fixed-proposal/demo modes instead offer to evaluate the supplied proposals again
and explicitly state that they make no LLM calls or new molecules.

To skip loading the configured run and start a fresh experiment immediately:

```bash
.venv/bin/python -m workflow_controller --config configs/team-selection.local.json --new-run
```

The CLI prints a command containing the generated `--run-id` and `--round-id 1`.
Keep that command to load its results or recover interrupted work. Repeating
`--new-run` creates another experiment; it does not resume the previous one.
`--run-id NAME` also lets you choose an ID explicitly, using the configured round
number unless you supply `--round-id`. Existing IDs retain the usual configuration
and state checks.

Press Enter, Ctrl+D, or Ctrl+C at the menu to exit without starting more work.
Use `--no-input` to exit after one result display. The menu is also disabled for
`--json`, redirected streams, and after errors; scripts never need to answer it.

### Stage limits and recovery

- The proposal limit is allocated evenly across configured seeds. `max_attempts`
  defaults to 1 **per seed**. Set it to 2 to permit one validation repair per seed;
  this can double the maximum number of API calls. SDK retries are disabled, each
  call has a token cap and 180-second timeout, and thinking is disabled.
- Each seed has saved Designer request/response files. Each attempt saves the exact
  NRP request, raw response, and accepted/rejected validation details. A saved
  response is replayed on restart; an attempt without a response is never retried
  automatically. Failed generation still exports reserved call counts and known
  token usage. Unknown token usage remains explicitly incomplete.
- The Designer and controller share the same filter configuration: molecular
  weight, heavy atoms, flexibility, assigned stereochemistry, and no radicals.
  Structures are canonicalized without neutralization or fragment removal.
  Deduplication covers the current run; no external novelty dataset is claimed.
- Only `local` mode assigns a chemical parent ID. `diverse` and `explore` retain
  their seed provenance in the Designer artifacts. The initial adapter uses an
  unrestricted local similarity band; tighter parent-similarity rules are not
  implemented. Pairwise shortlist diversity is enforced separately.
- ChemProp receives one ordered batch of eligible molecules. The controller saves
  the full batch before writing per-molecule prediction checkpoints. Interrupted
  checkpoint writes reuse the saved batch. Failed predictions remain visible and
  are not automatically retried. Output row identities and finite scores are checked.
- Docking reservations, recovery, and total budget behavior are unchanged. Failed
  docking attempts still consume a slot. Completed rounds rebuild exports without
  new generation, prediction, or docking calls.

`summary.json` counts proposals **forwarded by the Designer after its validation**.
It does not count rejected drafts from earlier repair attempts. Those drafts and
rejection reasons remain in `generation/seed_*/attempt_*/validation.json` and the
raw responses. `generation/usage.json` accounts for all reserved attempts.

## Where to read the code

- `workflow_controller/__main__.py`: selects the old or team adapters from config.
- `workflow_controller/team_generation.py`: seed allocation, schema mapping, API cache.
- `workflow_controller/team_scoring.py`: shared chemistry and verified ChemProp setup.
- `workflow_controller/controller.py`: stage execution and batch checkpoint distribution.
- `workflow_controller/terminal.py`: CLI dashboard, score/usage cards, and diagnostic capture.
- `src/molecular_designer/`: teammate prompts, parsing, typed outputs, and repair loop.
- `src/chemistry_scoring/`: teammate canonicalization, filters, descriptors, and inference.
- `tests/test_team_integration.py`: boundary, failure, and resume tests with controlled
  NRP/CLI responses. Those tests do not validate the real F2 model's predictions.
