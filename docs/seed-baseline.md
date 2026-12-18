# Four candidates and a seed baseline

This optional experiment docks one starting seed, then generates, screens, predicts,
and selects up to four candidates for docking. The whole run has a **five-attempt**
budget, including failed or interrupted calculations. Five attempts do not guarantee
five successful scores. No Critic agent or automatic multi-round planner is added.

## Run

From the repository, use the existing project virtual environment:

```bash
# Offline integration example: real chemistry, fixed proposals, synthetic scores.
.venv/bin/python -m workflow_controller --config configs/demo-seed-baseline.json --no-input

# Live NRP generation, the validated ten-epoch ChemProp model, and real F2 docking.
.venv/bin/python -m workflow_controller --config configs/team-seed-baseline.example.json --no-input
```

The live example requires the model files, NRP credentials, and native docking
dependencies described in [team integration](team-integration.md). Both commands
resume their existing run IDs. To deliberately start another independent experiment,
use `--new-run`; this creates another budget and can make new API/docking calls.
Use the printed resume command to recover an interrupted run.

## Configuration and execution

The new field belongs inside the `round` object:

```json
{
  "max_proposals": 4,
  "docking_batch_size": 4,
  "docking_budget": 5,
  "dock_seed_baseline": true
}
```

`dock_seed_baseline` defaults to false. When enabled, exactly one starting seed and
at least one docking slot are required. The seed must pass chemical screening.
Changing an existing experiment's budget or calculation settings requires a new
`run_id`; old configurations still resume without the new option.

1. Register the seed and a separate `seed_baseline` reference checkpoint.
2. Dock the seed through the existing cached, budgeted docking adapter. Use the
   same target, chemistry, pH, docking seed, and software settings as the candidates.
3. Generate at most four proposals, preserving existing validation and bounded
   repair behavior. Invalid, filtered, duplicate, prediction-failed, or undockable
   proposals do not receive replacement docking slots automatically.
4. Dock the qualifying candidates within the remaining budget. The new examples
   set `max_similarity: 1.0`, `max_per_scaffold: null`, no mode quotas, and no
   reference-membership exclusion. Chemical screening, deduplication, prediction,
   and dockability checks remain active. Portfolio caps therefore do not trim a
   batch of four qualifying candidates.
5. Export candidate comparisons and the baseline separately.

The seed's attempt is reserved before docking starts. A failed baseline remains
charged; candidate evaluation continues, with unavailable baseline comparisons.
A restart recovers a finished result or records the reservation as interrupted;
it never spends a replacement attempt automatically. Later rounds in the same run
can reuse a compatible seed result without another charge. Cache reuse is within
one run; independent runs have independent ledgers and budgets.

## Stored results

| Location | Added information |
| --- | --- |
| SQLite `stages` | `seed_baseline` reference and `baseline_docking:<molecule_id>` checkpoint |
| SQLite `attempts` | `evaluation_role: "seed_baseline"` for an attempt first made as a baseline |
| `seed_baseline.json` and `summary.json` | Seed ID, structure, attempt status, measurement, and artifact paths |
| `candidates.json` / `candidates.csv` | `seed_baseline_id`, `seed_baseline_improvement` |
| `docking_results.csv` | All this round's attempts, with an `evaluation_role` column identifying the baseline |
| `docking_analysis.json` / `docking_ranking.csv` | Baseline evidence and candidate-to-seed comparisons |

Positive improvement means better: for F2 docking, it is **seed score minus candidate
score**. The calculation requires successful measurements with matching endpoint,
units, and direction. Missing/failed/incompatible comparisons remain null, and
the analysis refuses to mix docking endpoints. A failed explicit baseline does
not silently fall back to a dataset score.

The live example uses `diverse` generation. Its candidate `parent_id` values remain
null; a reference seed is not automatically a chemical parent. Local-edit proposals
retain their actual parent links and can have both comparisons.

Candidate ranking, best-candidate fields, elites, promotions, diversity, success
rates, and the candidate funnel exclude attempts made solely as seed baselines.
The existing `docking_attempts` / `docking_succeeded` counts refer to candidates;
new `seed_baseline_attempts`, `seed_baseline_succeeded`,
`seed_baseline_failed_or_interrupted`, and `total_docking_attempts` counts explain
the split. The budget and total cost include **all** attempts. Analysis cost
additionally reports `candidate_docking_attempts` and `seed_baseline_attempts`;
its funnel cost ratios use candidate attempts. Cached baseline reuse can show a
successful baseline with zero new baseline attempts in that round.

`improvement.improved` still compares candidate discovery across rounds;
`improvement.improved_vs_seed_baseline` compares the run's best candidate with
the seed. This avoids treating the first generated candidate as an improvement
over the seed merely because it is the first result.

Docked 3D poses continue to be saved in each calculation's `poses.sdf`. Scores are
computational proxies, not experimental potency measurements.

## QED and synthetic accessibility

New rounds also calculate two supplementary local descriptors for registered seeds
and candidates: **QED** (0–1, higher indicates greater drug-likeness) and **SA Score**
(1–10, lower estimates easier synthesis). Both use the installed RDKit package;
no API, credentials, or additional docking is needed. They are descriptive metrics,
not new eligibility rules or ranking weights. SA Score does not provide a synthesis
route, and neither metric establishes activity or safety.

`molecule_metrics` stores explicit `qed` and `sa_score` columns keyed by molecule ID,
the input SMILES, calculation status/errors, and provenance: RDKit version, methods,
scorer source hashes, and the SA fragment-data hash. Original molecule payloads,
screening checkpoints, docking results, and run manifests stay intact. Individual
calculation failures remain null with an error; a successful companion metric is
retained. Each round exports the saved metrics for molecules registered up to that
round in `molecule_metrics.json` and `molecule_metrics.csv`. Completed-round replay
reads these annotations without recalculating them.

To enrich an existing run, or refresh annotations after changing calculator versions:

```bash
python -m workflow_controller.molecule_metrics --database runs/<run_id>/state.sqlite
```

The command takes the same run lock as the controller and reuses matching cached
annotations. To display the columns in TablePlus, apply
[`examples/readable-views.sql`](../examples/readable-views.sql) after enrichment and
refresh the connection. The script replaces only `molecule_details` and
`molecule_results`; the latter displays scores rounded to three decimal places,
while the table and JSON preserve full precision.

Methods: [RDKit QED](https://www.rdkit.org/docs/source/rdkit.Chem.QED.html) and
[Ertl and Schuffenhauer's synthetic-accessibility score](https://doi.org/10.1186/1758-2946-1-8),
using RDKit's `Contrib.SA_Score` implementation.

## Verification

[Recorded verification](seed-baseline-verification.json) includes 827 passing offline
tests and a real local F2 run using the four saved proposals from the earlier team
experiment. All five dockings completed: the seed scored -7.7 kcal/mol and the best
candidate scored -7.9 kcal/mol. The real run used no new LLM generation. Resuming
preserved all 25 checked exports and docking artifacts; all five SDF files contained
nine readable poses. A copy of the earlier, non-baseline experiment also resumed
with its six original exports byte-identical and no component calls.
