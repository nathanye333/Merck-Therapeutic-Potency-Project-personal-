# Savio setup and batch runs

These entry points adapt `nathan/push-15` for Linux compute nodes. They invoke
the existing `scripts/run_rounds.py` without modifying the Planner, Designer,
Critic, scoring, docking, selection, budgets, prompts, or experiment configs.
The Savio infrastructure on `jonathantemp` supplied the reference pattern;
its agent changes and additional research features are not included.

## One-command setup

Put the checkout under `/global/scratch/users/$USER/`. From the checkout root on
a Savio login node, run:

```bash
bash scripts/savio/submit_setup.sh --account fc_YOUR_PROJECT
```

Use your actual Savio allocation account. If it needs another partition or QoS,
add `--partition PARTITION --qos QOS`. The wrapper submits one `sbatch` job and
prints its job ID and log path. It creates the log directory before submission.
No packages are installed on the login node. Model files and credentials are
not needed to finish setup.

The setup job:

1. Loads Savio's `anaconda3` module when Conda is not already available.
2. Creates an isolated Python 3.12 Conda environment on scratch.
3. Installs the editable project and all extras in the unchanged
   `requirements.txt`, then runs `pip check`.
4. Downloads the public DOCKSTRING dataset and cluster split, validates their
   completeness, and builds the F2 basin index using this branch's existing code.
5. Checks the installed scientific libraries, RDKit embedding support,
   ChemProp API, F2 receptor files, Open Babel executable, and bundled Vina binary.

Setup keeps caches on scratch and can be rerun. It does not silently replace an
invalid existing dataset; inspect that file and use the data helper's explicit
`--force` option if replacement is intended. Failed cluster builds preserve the
existing split, basin index, and manifest. Do not update an environment while
jobs are using it; batch entry points coordinate environment access with locks.
Only successful setup writes `.savio/env/.savio-ready`; ordinary jobs refuse
incomplete environments. A failed retry clears the previous marker. If Conda
creation was interrupted before Python was installed, select a fresh
`SAVIO_ENV_PREFIX` or move the incomplete environment aside before resubmitting.

## Transfer local models and credentials

The default rounds config, `configs/team-planner-critic.json`, expects:

```text
models/chemprop_f2_full_cluster.ckpt
models/chemprop_f2_metadata.json
models/f2_pic50/experiment_v1/       # complete ensemble, manifest, evaluation/reference files
models/f2_pic50/dataset_v1/          # complete curated evidence bundle
models/f2_pic50_data_audit/          # linked assay/activity snapshot
.env                               # manually supplied NRP_LLM_API_KEY and other settings
```

Transfer complete bundles with their metadata. The separate
`configs/team-planner-critic.example.json` expects the ten-epoch ChemProp model
under `models/chemprop_f2_model_10ep/` instead. Other campaign configs may reference
additional seed or evidence files. Paths inside configs resolve relative to the
config's directory; command-line config, env, and seed paths resolve from the
repository root, where the batch wrapper runs.

No script creates, copies, sources, or prints your dotenv files. The original
driver loads the supplied `--env-file`. Credentials and models remain ignored by
Git. Keep private evidence datasets with the model transfer; setup downloads
only public DOCKSTRING data.

The original model loaders still enforce hashes, feature order, preprocessing
code, and exact library versions. In particular, a Torch `+cpu` version string
can differ from a transferred ensemble's recorded version. Setup uses the
unchanged requirements and default package index to preserve that contract,
even when the wheel includes CUDA libraries. Jobs use the existing CPU inference
behavior; no GPU is requested. Setup does not retrain or rewrite models.

## Submit rounds

```bash
bash scripts/savio/submit_rounds.sh --account fc_YOUR_PROJECT -- \
  --config configs/team-planner-critic.json --rounds 10 --env-file .env
```

Scheduler options go before `--`. All following options go to the original
driver with their quoting preserved. When omitted, this wrapper supplies
`--config configs/team-planner-critic.json` and `--env-file .env`; other defaults
come from the original driver. It checks configured input files before starting
the driver and reports missing optional evidence without changing fallbacks.
It does not increase configured proposal, docking, or planner round limits.

To request more CPUs or a different time limit:

```bash
bash scripts/savio/submit_rounds.sh --account fc_YOUR_PROJECT \
  --cpus 8 --time 12:00:00 -- \
  --config configs/team-planner-critic-le142-tools.json --rounds 10
```

Use at least `docking.num_cpus * docking.max_workers` CPUs (max_workers defaults
to one). Potency inference uses four Torch threads internally, so request at
least four CPUs when potency is enabled. The wrapper sets BLAS/OpenMP thread
limits from the allocation; it does not rewrite docking settings.
The input preflight rejects allocations smaller than these configured needs.

After transferring all private inputs, a run can be queued behind setup:

```bash
bash scripts/savio/submit_rounds.sh --account fc_YOUR_PROJECT \
  --dependency afterok:SETUP_JOB_ID -- --rounds 10
```

Resume using the original run ID and round index:

```bash
bash scripts/savio/submit_rounds.sh --account fc_YOUR_PROJECT -- \
  --config configs/team-planner-critic.json --rounds 10 \
  --run-id SAVED_RUN_ID --start-round 6 --env-file .env
```

The driver's existing checkpoint, budget, and ambiguous-request recovery rules
apply. A new submission without `--run-id` starts a fresh experiment. Do not run
two submissions against the same saved experiment simultaneously. Outputs remain
in the config's `output_root`, normally `runs/`; keep that directory on scratch.

## Verification and direct sbatch

Check all configured model contracts without sending LLM requests or docking:

```bash
bash scripts/savio/submit.sh --account fc_YOUR_PROJECT -- \
  python scripts/savio/verify_runtime.py --mode runtime \
  --config configs/team-planner-critic.json
```

`--mode inputs --config ...` is a standard-library-only input check, and
`--mode install` checks packages and native tools without requiring models.
The runtime check verifies model hashes and constructor contracts; it does not
perform full model predictions or a docking benchmark.

The generic wrapper also runs arbitrary project commands in the same batch
environment, for example the offline demo:

```bash
bash scripts/savio/submit.sh --account fc_YOUR_PROJECT -- \
  python -m workflow_controller --config configs/demo.json --new-run --no-input
```

For raw `sbatch`, export the repository path explicitly because Slurm spools the
batch script away from its source directory:

```bash
export SAVIO_PROJECT_ROOT="$PWD"
mkdir -p .savio/logs
sbatch --account=fc_YOUR_PROJECT --partition=savio3_htc \
  --nodes=1 --ntasks=1 --cpus-per-task=4 --time=24:00:00 \
  --chdir="$PWD" --export=ALL --output='.savio/logs/rounds-%j.out' \
  scripts/savio/job.sh bash scripts/savio/rounds.sh \
  --config configs/team-planner-critic.json --rounds 10 --env-file .env
```

Raw setup submission similarly uses `scripts/savio/setup.sh`; create the log
directory and export `SAVIO_PROJECT_ROOT` first. The wrappers do this for you.

## Storage, overrides, and monitoring

Defaults use one task on one `savio3_htc` node. Setup requests one CPU and 12
hours; ordinary jobs request four CPUs and 24 hours. No memory, QoS, or account
is assumed beyond the account you supply. Choose resources your association
permits; `--mem` is available when your partition requires an explicit request.

| Setting | Purpose |
| --- | --- |
| `SAVIO_ACCOUNT`, `SAVIO_PARTITION`, `SAVIO_QOS` | Scheduler defaults; command flags override these |
| `SAVIO_CPUS`, `SAVIO_TIME`, `SAVIO_MEM` | Ordinary job resource defaults |
| `SAVIO_SETUP_CPUS`, `SAVIO_SETUP_TIME`, `SAVIO_SETUP_MEM` | Setup job resource defaults |
| `SAVIO_ENV_PREFIX` | Alternate scratch Conda environment location |
| `SAVIO_CACHE_DIR` | Alternate scratch cache location |
| `SAVIO_CONDA_MODULE` | Conda module name, normally `anaconda3` |
| `SAVIO_CONDA_EXE` | Existing Conda executable, bypassing module discovery |
| `SAVIO_DATASET_SOURCE`, `SAVIO_CLUSTER_SOURCE` | Copy already downloaded public TSV files |
| `SAVIO_SKIP_DATASET=1` | Skip public-data setup when your config does not need it |
| `SAVIO_SCRATCH_ROOT` | Alternate site scratch root; defaults to `/global/scratch/users/$USER` |

Environment, caches, logs, and setup state live under the ignored `.savio/`
directory by default. Per-job scratch temporary directories are removed when
the shell exits; saved experiment outputs are kept. Scratch is working storage:
copy important run results to persistent storage.

```bash
squeue -u "$USER"
sacct -j JOB_ID --format=JobID,State,ExitCode,Elapsed
tail -f .savio/logs/merck-JOB_ID.out
```

This adaptation has local Linux mock submission and offline regression checks;
an actual Savio allocation, package installation, transferred-model prediction,
and live LLM run must be verified on Savio. Batch nodes need network access for
installation/public-data downloads and live LLM endpoints. Nothing provisions
API keys or changes network access.

Savio reference documentation: [Python and Conda](https://docs-research-it.berkeley.edu/services/high-performance-computing/user-guide/software/using-software/using-python-savio/),
[Slurm examples](https://docs-research-it.berkeley.edu/services/high-performance-computing/user-guide/running-your-jobs/scheduler-examples/),
and [scratch storage](https://docs-research-it.berkeley.edu/services/high-performance-computing/user-guide/data/staging-data/).
Public dataset files come from the [official DOCKSTRING Figshare collection](https://doi.org/10.6084/m9.figshare.16511577).
