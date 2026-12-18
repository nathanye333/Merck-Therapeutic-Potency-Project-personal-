# Experimental thrombin pIC50 predictions

The optional potency path fine-tunes the CheMeleon encoder through Chemprop 2.3.1
and a PyTorch regression loop. It produces **research annotations**, independent
of the existing Chemprop docking surrogate and DOCKSTRING scores. Predictions do
not affect candidate selection, docking attempts, success counts or hit claims.

## Endpoint and curation

`pIC50 = 9 - log10(IC50_nM)`; higher is better. This is a dimensionless logarithmic
endpoint, never kcal/mol. Only positive, finite, exact (`=`) experimental IC50
measurements in nM are admitted. Ki, Kd, bounded observations, generated
molecules and docking scores cannot supply training labels.

The first dataset uses locally saved ChEMBL activity/assay snapshots for
CHEMBL204 / human thrombin, UniProt P00734. It requires confidence 9, human assay
organism and binding-assay annotations. Unknown-origin enzymes, variants and
descriptions involving plasma, clotting, platelets, cellular activity or
competitor additives are withheld. These conservative metadata rules are an
auditable first-pass curation, not a substitute for checking original papers.
BindingDB audit records lack sufficient assay metadata and stay in a review
queue; the larger discovery pool is **not** silently treated as training data.

The standardization contract is RDKit Cleanup → FragmentParent → Uncharger →
SanitizeMol → canonical isomeric SMILES. Stereochemistry remains distinct; no
tautomer canonicalization is performed. Inference uses exactly the same code and
RDKit version. The original molecule/docking structure is never overwritten.
Exact structure/assay/value duplicates are removed. Structures with a pIC50
measurement span greater than one log unit are excluded; other measurements are
aggregated as the median of the per-assay medians. Assay conditions still vary,
so predictions do not describe a particular Merck assay.

```sh
python -m workflow_controller.potency_data \
  --snapshots models/f2_pic50_data_audit \
  --output models/f2_pic50/dataset_v1
```

This writes a record audit, dataset, training CSV, immutable split assignments,
source hashes and curation report. Existing dataset files are not overwritten.

## Training and evaluation

Install `.[potency]`. Download the official encoder weights from
<https://zenodo.org/records/15460715/files/chemeleon_mp.pt> into the local models
directory. Training never uploads molecules or calls an LLM.

```sh
python -m workflow_controller.potency_training \
  --dataset models/f2_pic50/dataset_v1 \
  --foundation models/f2_pic50/chemeleon_mp.pt \
  --output models/f2_pic50/experiment_v1
```

The 70/15/15 scaffold split keeps entire achiral Bemis–Murcko scaffold groups
together, including enantiomers. A separate publication split connects all
documents sharing a molecule, preventing source groups from crossing partitions.
Target normalization uses training labels only. Validation MAE selects the best
epoch and frozen versus fine-tuned encoder; test labels do not select models.
Three seeds form the scaffold ensemble. The training set is deliberately not
expanded with the locked test set for deployment.

The publication stress test uses a fixed frozen encoder with one seed, selecting
its epoch only on publication-validation rows. This avoids using scaffold-model
selection to indirectly inspect publication-test labels. It evaluates transfer
features under source shift, rather than the exact three-member deployment ensemble.

The saved protocol declares the evaluation criteria before test evaluation:
ensemble MAE must beat mean and nearest-neighbour predictions, be no more than
5% worse than Random Forest MAE, and have positive Spearman correlation. Passing
this initial benchmark still leaves the model as `research_only`. Results include
MAE, RMSE, Spearman correlation, source-group robustness and errors by similarity.

Weights, settings, target scalers, seeds, package versions, dataset/split hashes
and the training-reference structures are saved in one versioned model bundle.
Checkpoint loading uses `torch.load(..., weights_only=True)` and verifies hashes.

## Add predictions to a saved experiment

```sh
python -m workflow_controller.potency \
  --database runs/team_f2_seed_baseline_fixed_validation/state.sqlite \
  --model-dir models/f2_pic50/experiment_v1
```

This command only enriches the existing SQLite database and writes supplemental
exports. It does not initialize generation or docking components. Model versions
and input structures form the cache key. Failed predictions are saved and are
not silently retried on resume. A new model version creates new rows and becomes
the active model; all previous versions remain in the table.

For future controller runs, add this top-level block to the existing config:

```json
{
  "potency": {"model_dir": "../models/f2_pic50/experiment_v1"}
}
```

Paths are relative to the configuration file. Model validation occurs before the
round starts. The optional predictor scores the saved parent and eligible
candidates at completion or on an explicitly configured resume. Without this
block, no potency inference is performed.

## SQLite and TablePlus

- `potency_models` stores each complete model manifest.
- `molecule_potency_predictions` stores one result per molecule/model/input hash.
- `potency_active_model` identifies the version displayed in the compact views.

Run the descriptor backfill if needed, then apply `examples/readable-views.sql`
to upgrade the read-only views. `molecule_results` includes `predicted_pic50`,
`pic50_vs_seed`, `pic50_ensemble_sd`, `nearest_training_similarity`,
`pic50_applicability` and `pic50_status`. Detailed rows also expose the model ID.
Parent comparisons use the explicit round baseline and the same model version;
positive differences mean higher predicted potency. Missing/failed baselines
produce NULL comparisons. Round exports exclude molecules from later rounds.

The sample SD of three models measures **model disagreement**, not a calibrated
confidence interval. Nearest-neighbour similarity uses chiral Morgan radius-2,
2048-bit Tanimoto fingerprints against the actual training partition only.
Similarity below 0.4 is flagged `low_similarity`. Other predictions require a
passing benchmark and at least 15 test observations with MAE ≤1.0 in their
similarity stratum to receive `within_evaluated_similarity_range`; otherwise
they retain an explicit validation warning. These are initial reporting rules,
not universal chemical-domain thresholds or guarantees of accuracy.

A publication holdout with nonpositive rank correlation or MAE no better than
the mean baseline produces `source_generalization_unproven` even when scaffold
results look adequate. Low-similarity molecules keep the more direct
`low_similarity` warning. Full evaluation remains available in the model bundle.

Official reference: [CheMeleon with Chemprop](https://chemprop.readthedocs.io/en/main/chemeleon_foundation_finetuning.html).

## Local verification, 2026-10-12

The initial conservative dataset contains 707 unique structures: 495 training,
106 validation and 106 test molecules for each grouping protocol. The selected
configuration fine-tunes the encoder; seeds 17, 29 and 43 stopped after 30, 18 and
28 epochs respectively, retaining their best validation checkpoints.

| Scaffold test, 106 molecules | MAE (pIC50) | RMSE | Spearman |
|---|---:|---:|---:|
| CheMeleon ensemble | 0.849 | 1.085 | 0.663 |
| Random Forest | 0.811 | 1.012 | 0.696 |
| Nearest neighbour | 0.912 | 1.257 | 0.661 |
| Mean | 1.279 | 1.476 | — |

The ensemble meets the preset scaffold criterion (including the 5% Random
Forest tolerance), but does **not** outperform Random Forest. The separate
fixed frozen-encoder publication test yields MAE 1.082 and Spearman −0.068,
showing weak transfer across sources. This stress check uses one frozen model,
not the deployed fine-tuned ensemble; it is evidence of a limitation rather
than a measured publication-test score for that ensemble.

All five molecules in `team_f2_seed_baseline_fixed_validation` now have saved
predictions and `low_similarity` warnings (nearest training similarity
0.192–0.236). Model agreement must not be mistaken for reliability outside its
training chemistry. These values are available for inspection and are not used
to claim potency improvements or rank future docking selections.

The local run has a pre-enrichment SQLite backup. Seven existing tables and 13
existing round artifacts were preserved exactly. Repeating the backfill made
zero new predictions and reproduced identical supplemental exports. TablePlus
was refreshed and the new columns verified. See `potency-verification.json` for
the model identity, package versions and test results.
