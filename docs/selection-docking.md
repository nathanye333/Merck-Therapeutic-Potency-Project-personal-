# Part 2: candidate selection, docking ranking, and DOCKSTRING

This is the code that decides **which molecules are worth a docking slot** and turns **docking results
into the facts the Critic and Planner need**. It lives in `src/docking_selection/` and plugs into the
controller through the existing `Selector` contract. Scores here are computational proxies
(ChemProp predictions, DOCKSTRING/Vina docking), never experimental potency.

```text
Designer → screening → ChemProp → PortfolioSelector → DOCKSTRING docking → analysis → Critic / Planner
                                   (this page)                              (this page)
```

| You want to... | Use |
| --- | --- |
| Pick the top-k to dock, balancing predicted potency, diversity, novelty, and search mode | `PortfolioSelector` (`selection` config block) |
| Avoid wasting docking slots on molecules DOCKSTRING will reject | `DockabilityChecker` (on by default inside the selector) |
| Start from known/top molecules instead of a lead | `python -m docking_selection seeds` |
| Decide what "elite" means in kcal/mol | `python -m docking_selection thresholds` |
| Rank docked molecules, keep an elite archive, compute the round metrics | `python -m docking_selection analyze`, or the `analysis` config block |
| Check that local docking reproduces DOCKSTRING dataset scores | `python -m docking_selection check-dataset` |

## 1. Candidate selection

The controller scores every eligible molecule with ChemProp, then hands the list to the selector with a
limit of `min(docking_batch_size, remaining budget)`. The Part 4 reference selector (`DiverseSelector`) ranks
by predicted score and skips near-duplicates. `PortfolioSelector` keeps that behavior as a special case and
adds what the team's design calls for.

**Why not just take the best ChemProp scores?** ChemProp is a cheap, noisy ranker that is least reliable for
exactly the molecules we most want to learn about (diverse and explore ones), and a failed docking still
spends a slot. Ranking by score alone would fill every slot with near-copies of one series, starve the
diverse/explore molecules (which can only become elite seeds once they are *docked*), and spend slots on
molecules that are already known or that DOCKSTRING cannot process.

### What it does

1. **Hard exclusions** (recorded with reasons in the report): exact members of the reference set (a known
   molecule is not a discovery) and molecules the dockability pre-flight says DOCKSTRING will reject.
2. **Potency**: rank-normalized predicted score in [0, 1], direction-aware (`minimize`/`maximize`). Rank
   scaling stops one outlier prediction from compressing everyone else.
3. **Greedy slot filling.** One slot at a time, pick the highest-utility feasible molecule, where utility is
   a weighted mean of
   * *potency* (always),
   * *diversity* = 1 − max Tanimoto to the molecules already selected (and, for diverse/explore molecules,
     to everything docked in earlier rounds),
   * *novelty* = 1 − max Tanimoto to the reference set. Applied only to diverse/explore/unknown molecules:
     a local-search child is *supposed* to resemble its known parent.

   Weights are renormalized over the terms that apply to each molecule. Feasible means within
   `max_similarity` of every selected molecule and under the per-scaffold cap.
4. **Per-mode quotas** (optional). With `mode_allocation` set (for example 50/30/20), the slots are split
   over the modes present by largest remainder, so diverse/explore molecules are not crowded out by
   higher-predicted local ones. Quotas are entitlements, not guarantees: a slot with no feasible candidate
   in its mode spills to the best feasible candidate of any mode. Thresholds are never relaxed, so fewer
   than `limit` molecules is a valid outcome.
5. **Deterministic.** Ties break by `candidate_id`; no randomness; shuffling the input does not change the result.

With `weights = {potency: 1, diversity: 0, novelty: 0}`, no quotas, no scaffold cap, no reference, and
`require_dockable: false` it selects exactly what `DiverseSelector` selects. This is tested against a
reimplementation across both directions, similarity caps, and limits, and in `tests/test_selection_integration.py`
against the controller's real `DiverseSelector` on 240 seeded random candidate sets with many tied scores.

### Search-mode provenance

The controller's proposal schema is `{smiles, parent_id, hypothesis}` and only local proposals carry a
`parent_id`, so the mode of a diverse/explore molecule is not on the candidate row. The selector recovers it
from the Designer's per-seed records (`designer_responses` in the saved generation payload), matching by the
controller's canonical SMILES and then by the proposal's own SMILES. If neither exists it falls back to
`parent_id` (local) and otherwise reports `unknown`; it never guesses. Mode quotas therefore only bite when
the generator records modes (the team Designer does; the fixed-proposal and NRP-only generators do not).

### Configuration

```json
"selection": {
  "weights": {"potency": 0.60, "diversity": 0.25, "novelty": 0.15},
  "max_similarity": 0.85,
  "max_per_scaffold": 2,
  "mode_allocation": {"local": 0.5, "diverse": 0.3, "explore": 0.2},
  "exclude_reference_members": true,
  "require_dockable": true,
  "check_embedding": true
}
```

| Field | Default | Meaning |
| --- | --- | --- |
| `weights.potency` / `diversity` / `novelty` | 0.60 / 0.25 / 0.15 | Utility weights (≥ 0; potency + diversity > 0) |
| `max_similarity` | 0.85 (or the top-level `max_similarity`) | Pairwise Tanimoto cap among selected; equal is allowed, above is rejected |
| `max_per_scaffold` | 2 | Cap per generic Bemis–Murcko scaffold; acyclic molecules exempt; `null` = no cap |
| `mode_allocation` | none | Quota weights over `local`/`diverse`/`explore`; `null` = no quotas |
| `exclude_reference_members` | true | Never dock exact members of the reference set |
| `require_dockable` | true | Run the DOCKSTRING pre-flight (see §2) |
| `check_embedding` | true | Include the 3D embedding/force-field step in the pre-flight |

Omit the `selection` block entirely and the Part 4 `DiverseSelector` runs exactly as before; saved runs and
their manifests are unaffected. The selector's `signature` (weights, caps, reference digest, pre-flight
settings, source hashes) is frozen in the run manifest like every other component, so changing any of it
requires a new `run_id`.

### What the selector records

Each selected molecule's `selection_reason` is one line, for example

```text
portfolio_v1 | mode=diverse | predicted=-9.213 kcal/mol (pool rank 2/14) | utility=0.874 | novelty=0.62 | nearest_selected=0.31 | slot=2/3
```

The full report (every pool member's rank, mode, utility, and `blocked_by`; every exclusion with its reason;
the quotas) is saved as the round's `selection_report` stage and included in `docking_analysis.json`.
`blocked_by` says why an unselected molecule stayed out: `similar_to:<id>@<sim>`, `scaffold_cap:<scaffold>`,
`outranked`, or `limit_reached` (it never competed, for example because quotas gave every slot to other modes).

## 2. DOCKSTRING

### Docking itself

Docking is unchanged from Part 4: `workflow_controller.docking.DockstringDocker` runs `load_target(...).dock(...)`
in a separate, time-limited process and recovers results after a crash. DOCKSTRING 0.3.4 supports Linux and
macOS only (it ships Vina binaries for those), so real docking cannot run natively on Windows.

### Dockability pre-flight (`DockabilityChecker`)

A failed or interrupted docking attempt **still consumes a slot** of the run's budget, so molecules DOCKSTRING
will certainly reject should never be selected. The checker runs the same early steps as
`dockstring.target.Target.dock`: parse, uncharge, `check_mol` (no explicit hydrogens, no radicals, one
fragment), then 3D embedding and force-field setup. With DOCKSTRING installed it calls DOCKSTRING's own helpers
(`backend: dockstring_utils`); otherwise it uses an RDKit re-implementation with identical semantics
(`rdkit_mirror`). Against the real 0.3.4 package both backends gave identical results on a 21-molecule battery.

Reason codes: `unparseable_smiles`, `explicit_hydrogens`, `radical`, `multiple_fragments`,
`sanity_check_failed`, `too_many_heavy_atoms`, `embedding_failed`, `no_force_field_parameters`,
`force_field_optimization_failed`.

**It is an approximation, not a guarantee.** DOCKSTRING protonates with Open Babel at pH 7.4 before
embedding, and Vina can still find no pose; neither is modeled (the signature lists them under `skips`). It
only screens out clear failures. Cost: ordinary molecules take about 10–30 ms; an unembeddable one burns its
whole attempt budget (0.2–2.6 s here). Results are memoized per SMILES.

### The DOCKSTRING dataset

260,148 molecules docked against 58 targets, including F2. It is **not** shipped with the package and is not
downloaded implicitly. Download it deliberately (hundreds of MB; URL in `dockstring_data.DATASET_URL`, also
`download_dataset(confirm=True)`) to `dockstring.utils.get_dataset_path()` or any path you pass with
`--dataset`. The code parses only the target column itself rather than calling `dockstring.dataset.load_dataset()`,
which loads all 58 targets into nested dicts and downloads silently.

What it is used for:

| Use | How |
| --- | --- |
| **Seeds** | `python -m docking_selection seeds --dataset PATH` picks *elite* seeds (best-scoring, mutually dissimilar, distinct scaffolds) and *diverse* seeds (good scores, far from the elites) with the project's size/element filters. Paste the SMILES into `round.seeds`. Never relaxes a threshold; warns if fewer than requested exist. |
| **What "elite" means** | `thresholds` prints score percentiles; `analysis.elite_dataset_top_fraction` turns "top 1% of DOCKSTRING F2" into a kcal/mol cutoff. |
| **Parent baselines** | Seeds taken from the dataset have a known F2 score, so local children get an *improvement vs parent* without spending a docking slot. Exact InChIKey matches only; flagged as dataset-derived. |
| **Novelty reference** | `dockstring_dataset.use_as_reference` excludes exact dataset members from docking and scores graded novelty. `reference_top_n` bounds the cost (fingerprinting all 260k molecules is estimated at about a minute and under 150 MB; not measured on the real file). |
| **Consistency check** | `check-dataset` docks N dataset molecules with the controller's settings and reports MAE/bias/R²/rank correlation against the dataset. |

**Caveat that matters.** The dataset was generated with DOCKSTRING's default `seed=974528263`, pH 7.4, and
older RDKit/Open Babel; the DOCKSTRING README itself says scores on macOS "do not always perfectly match"
Linux, and recommends testing whether your install matches before mixing precomputed with local scores. This
project treats **`seed=974528263` as the ground-truth Vina seed** (same as the dataset). Scores from other
seeds (e.g. historical `seed=42` runs) are **not interchangeable**. Newer RDKit/Open Babel can still shift
scores vs the published file — run `check-dataset` before relying on dataset-derived baselines or percentile
thresholds. Dataset lookups assume the file's InChIKey column is the standard InChIKey of its SMILES;
`thresholds` prints `inchikey_agreement` so you can confirm that on the real file.

## 3. After docking: ranking, elites, and metrics

`analysis` reads the controller's SQLite ledger read-only and writes, per round, into `runs/<run_id>/round_NNN/`:

| File | For |
| --- | --- |
| `docking_analysis.json` | Everything below; the Critic's input |
| `docking_ranking.csv` | This round's docked molecules, best first |
| `elites.json` | Planner-facing view: current elites, promotions, last improvement, rounds since improvement |

Files are a pure function of the ledger: rerunning produces byte-identical output, and they can be rebuilt at
any time. The **elite archive** is replayed from all completed dockings (no extra state): best-first, a
molecule is admitted unless it is worse than the threshold, too similar (> `niche_similarity`, default 0.70) to
a better elite, over the scaffold cap, or the archive is full. The niche rule keeps ten near-identical siblings
of one hit from filling the archive; `niche_similarity: 1.0` makes it a plain top-N. A diverse/explore molecule
that reaches an elite score is admitted regardless of origin and reported as a `cross_mode` promotion.
A record from an earlier round that re-enters because its niche-mate was displaced is marked `resurrected` and
is not counted as this round's discovery.

| Block | Contents |
| --- | --- |
| `funnel` | proposed → valid → unique → eligible → predicted → selected → docked → succeeded, with validity, uniqueness, selection, and docking-success rates and docks per success |
| `ranking` | rank, score, mode, seed, parent, predicted score, parent baseline and improvement, novelty, elite flag, percentile in run, DOCKSTRING top-fraction |
| `improvement` | best before/this round, delta, `improved`, `last_improvement_round`, `rounds_since_improvement`, best by round |
| `parent_improvement` | counts, mean/median/best, split by baseline source (`docked_in_run` vs `dockstring_dataset`) |
| `elites` | members, promoted, demoted, cross-mode count, elite diversity |
| `diversity` / `novelty` | for the docked set *and* the full predicted population, reported separately as the README requires |
| `surrogate_agreement` | Spearman/Pearson, MAE, bias, worst disagreements between ChemProp and docking |
| `success` | declared criteria, numerator, and both denominators; **undefined** (not invented) if no endpoint criterion is declared |
| `per_mode` / `per_scaffold` | which search modes and series are working |
| `selection` | the selector's report |
| `notes` | caveats: synthetic scores, dataset-derived baselines, partial rounds, failed dockings that still spent budget |

Comparisons only ever happen between measurements with the same endpoint, units, and direction; mixed
endpoints raise an error instead of being ranked together. Derived statistics are rounded to 6 decimals so a
float artifact (`10.4 − 9.9 = 0.5000000000000004`) cannot flip a strict "improved by more than epsilon" test.

```json
"analysis": {
  "elite_size": 10, "niche_similarity": 0.70, "elite_dataset_top_fraction": 0.01,
  "success_score_threshold": -9.4, "require_parent_improvement": false,
  "require_novel": true, "improvement_epsilon": 0.0
}
```

`elite_score_threshold` / `success_score_threshold` give an absolute bar; `*_dataset_top_fraction` derives it
from the dataset (give one or the other). The `-9.4` above is the example `soft_threshold` from
`examples/designer_request.json`, not a validated F2 target.

## 4. Running it

For a small live integration without downloading the DOCKSTRING dataset, use
`configs/team-selection.example.json` with the validated ten-epoch model and local
metadata. For an offline run, use `configs/demo-selection.json`. The commands and
cost limits are in the [team integration guide](team-integration.md#enable-part-2-selection-and-analysis).
The larger example below needs both its configured model files and a local dataset.

```bash
python -m pip install -e '.[dev,scoring,docking]'

# Optional: seeds and thresholds from the DOCKSTRING dataset (download it deliberately first)
python -m docking_selection thresholds --dataset data/dockstring-dataset.tsv
python -m docking_selection seeds --dataset data/dockstring-dataset.tsv --n-elite 3 --n-diverse 3 --out seeds.json

# One round with selection + analysis (copy and edit; paths are relative to the config)
cp configs/selection.example.json configs/selection.local.json
python -m workflow_controller --config configs/selection.local.json

# Re-derive the analysis for any finished run/round
python -m docking_selection analyze --run-dir runs/team_f2_selection --round 1 --success-threshold -9.4

# Does this machine reproduce dataset scores? (Linux/macOS with DOCKSTRING + Open Babel)
python -m docking_selection check-dataset --dataset data/dockstring-dataset.tsv --n 20 --workdir runs/_calibration
```

From Python, without the controller:

```python
from docking_selection.selector import PortfolioSelector, SelectionConfig
selector = PortfolioSelector(fingerprint=None, config=SelectionConfig(mode_allocation={"local": .5, "diverse": .5}))
shortlist, report = selector.select_detailed(scored_rows, limit=3, context={"generation": generation, "attempts": attempts})

from docking_selection.analysis import write_round_analysis
analysis = write_round_analysis("runs/my_run", round_id=2)
```

A controller-side contract note: a selector that sets `uses_context = True` is called as
`select(candidates, limit, context)` (and `select_detailed` if present) with the round's seeds, generation
payload, and earlier completed dockings. Selectors without that attribute are called exactly as before.

## 5. What has and has not been verified

Verified on the original Part 2 branch (automated tests; Windows, Python 3.13, RDKit 2026.03):
* Selection, ranking, elite logic, metrics, bridge, CLI, and dataset parsing against hand-computed expectations,
  mutation-tested; selector equivalence to `DiverseSelector`; determinism under input shuffling.
* The DOCKSTRING helper interface, dataset location/URL, and F2 target files against the **real**
  `dockstring==0.3.4` package (`tests/test_docking_selection_dockstring_real.py`, skipped if it is not installed).
* The controller integration (context hook, `selection_report` stage, resume without re-selecting, legacy
  selectors, config wiring, the full command line) with real RDKit and the real SQLite ledger and fake
  predictor/docker (`tests/test_selection_integration.py`).

Verified after integration on macOS (2026-10-08):
* The combined default test suite passed: **778 passed, 2 skipped, 6 deselected**, plus 6 subtests.
  The suite includes the real POSIX lock, DOCKSTRING helper checks, and the offline selection demo.
* The CLI retains ordered progress messages and reports cached rounds correctly. Repeating a selection
  round preserves all nine JSON/CSV/event exports without generating, scoring, selecting, or docking again.
* The existing real `team_f2_run_002` resumes with all six original exports byte-identical and scientific
  calls blocked. The small live example loads the downloaded model; a selection-only preview accepted
  its four saved ChemProp predictions and selected one candidate using the new dockability checks.
* SQLite fallback tests explicitly inject `SQLITE_CANTOPEN` for the original file while reading temporary
  copies with real SQLite. This exercises recovery on both platforms without assuming that a blocked
  WAL-index path always makes an in-place read fail.

**Remaining validation:**
* No fresh NRP call, ChemProp inference, or Vina docking was run for this integration. The unchanged docking
  adapter was verified in earlier Part 4 live runs; the new combined live round is still to be executed.
  `check-dataset` is the way to measure agreement with dataset scores on your machine.
* **The real DOCKSTRING dataset was not downloaded**, so nothing was run against the 260k-molecule file:
  parsing is tested on synthetic files in the same layout, and load/seed/lookup timings were measured only on
  a 20,000-row synthetic file. The InChIKey assumption is exactly what `thresholds` checks on the real file.
* The selection preview checks compatibility, not scientific quality. The suitability of the default
  weights (0.60/0.25/0.15), the 0.70 niche similarity, and thresholds such as `-9.4` remains unvalidated.

## 6. Known limitations

* The pre-flight is approximate (§2). The reference set is exact-membership plus fingerprint similarity over
  standardized SMILES; it is not a novelty claim against the literature.
* The team `TeamGenerator` currently uses a single `search_mode` per round, so mode quotas are inert until the
  Planner supplies mixed-mode seeds. `unknown`-mode molecules receive slots only by spill.
* Docking can run concurrently via ``docking.max_workers`` (default 1). Prefer
  ``num_cpus: 1`` when ``max_workers`` is large so Vina threads do not oversubscribe the host.
* Older controller exports can attach a docking to duplicate rows. The current controller and this
  analysis attach candidate dockings only to eligible rows; consumers of older files should filter on
  `eligible`. Explicit [seed baselines](seed-baseline.md) are reported separately from candidate discoveries.
* The elite archive replays the full history each time (O(records × archive size)); fine for the sizes here,
  not measured for very long runs.
