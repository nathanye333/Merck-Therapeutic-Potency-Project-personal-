# Merck Therapeutic Potency Project

A resumable research harness for molecular optimization against human thrombin (F2). The Strategy Planner assigns parents and search modes, the Molecular Designer proposes structures, and the controller validates with RDKit, predicts with ChemProp, selects candidates, and docks them with DOCKSTRING. Round analysis and optional Critic feedback inform the next plan. Scores are computational research outputs.

**Team** Jonathan Yu, Nathan Ye, John Han, and Jinyi Lu.

## Local setup

Use Python 3.12 on macOS, Linux, or WSL for the team environment. Run these commands from the repository root.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m workflow_controller --config configs/demo.json --new-run --no-input
```

The demo runs RDKit validation with fixture proposals and synthetic scores. It needs neither API credentials nor model files. Check the resulting `runs/<run_id>/round_001/summary.json`. Run `python -m pytest -q` for the offline suite. The default test configuration excludes the `live` and `native` markers.

## Live smoke test

Install the live dependencies with `python -m pip install -r requirements.txt`. Copy `.env.example` to `.env` if needed and set `NRP_LLM_API_KEY`. Get the trained ChemProp checkpoint and its matching metadata from the team. [Model setup and validation](docs/team-integration.md)

The two-round smoke config expects `models/chemprop_f2_full_4096_d01_v1/best.pt` and `models/chemprop_f2_metadata.json`. If your bundle uses different paths, update a copy of the config saved as `*.local.json` in `configs/`. Paths are relative to the config file.

```bash
python scripts/run_rounds.py \
  --config configs/week10-f2-live-smoke.example.json \
  --rounds 2 --env-file .env
```

This preset permits up to three docking attempts across the run and exercises Planner, Designer, Critic, and Experiment Memory integration. It also serves as a check before launching a longer campaign. [Experiment Memory](docs/memory-retrieval.md) · [Planner and Critic integration](docs/planner-critic-integration.md) · [Savio setup](docs/savio.md)

## F2 research runs

Both presets start from checked-in seed lists derived from DOCKSTRING. Their configs point to the companion F2 ChemProp checkpoint and metadata, the pIC50 bundle, and the DOCKSTRING public data under `data/`. Use the matching team artifacts for reproducing runs. [QED-pen preset](configs/team-planner-critic-f2-qed-pen-in-run-scaffold-redesign.json) · [Raw F2 preset](configs/team-planner-critic-f2-dockstring-underlimit-soft13.json) · [Dataset setup](docs/savio.md)

| Objective | Configuration | Behavior |
| --- | --- | --- |
| QED-pen | `team-planner-critic-f2-qed-pen-in-run-scaffold-redesign.json` | Minimizes raw F2 + 10 × (1 − QED). Explores new scaffolds from measured in-run parents. |
| Raw F2 | `team-planner-critic-f2-dockstring-underlimit-soft13.json` | Minimizes raw docking score. Pass `--underlimit-followup` to enable measured-parent follow-up and batch sizing based on the eligible scaffold pool. |

### Start a QED-pen run

```bash
python scripts/run_rounds.py \
  --config configs/team-planner-critic-f2-qed-pen-in-run-scaffold-redesign.json \
  --rounds 100 --env-file .env
```

### Start a raw F2 run

```bash
python scripts/run_rounds.py \
  --config configs/team-planner-critic-f2-dockstring-underlimit-soft13.json \
  --underlimit-followup --rounds 100 --env-file .env
```

### Resume an existing run

Use the original config and the saved run ID printed at launch. Keep the run directory, including SQLite and the round artifacts, together. This example resumes a raw F2 run after round 55 and schedules rounds 56 through 100. [Resume and recovery](docs/part4.md)

```bash
python scripts/run_rounds.py \
  --config configs/team-planner-critic-f2-dockstring-underlimit-soft13.json \
  --run-id YOUR_SAVED_RUN_ID --start-round 56 --rounds 45 \
  --underlimit-followup --env-file .env
```

For QED-pen, use the original QED-pen config and omit `--underlimit-followup`. `--rounds` counts rounds from `--start-round`. A launch without `--run-id` creates a fresh run.

## Use the harness for a discovery campaign

1. **Define the research question.** Choose the target, starting series, objective, chemistry limits, and docking budget. The included presets are for thrombin. To adapt the harness to another target, supply a compatible receptor and docking setup, a validated surrogate with matching endpoint metadata, suitable seeds, and reference data for novelty and baselines. Review the F2-specific planner prompts and allocation rules as part of that setup. [Model setup](docs/team-integration.md) · [Docking and reference data](docs/selection-docking.md)
2. **Set up a controlled run.** Copy the closest preset to a `*.local.json` file in `configs/`. Use the raw F2 preset for a docking-score objective or QED-pen to prioritize docking alongside the QED drug-likeness score. Record the config, starting seeds, random seed, model artifacts, and docking settings. Use the live smoke test to verify the environment, then run a short pilot on the actual campaign inputs before allocating a larger budget.
3. **Review candidate series.** Start with `multi_round_report.json` for the trajectory. In `docking_analysis.json`, use `funnel` to see where candidates dropped out, `ranking` to inspect scores and parent comparisons, and `per_scaffold` to see whether results span several series. Use `candidates.csv` and `agent_traces.json` to trace a candidate ID back to the generation and selection decisions. [Round analysis schema](docs/selection-docking.md#3-after-docking-ranking-elites-and-metrics)
4. **Prioritize follow-up.** Compare candidates and baselines scored under the same objective and docking settings. Review representative docking poses, the parent-to-child changes, and the spread across scaffolds before shortlisting molecules. ChemProp, docking, QED, and any predicted pIC50 supply different kinds of computational evidence. Use the shortlist to plan experimental follow-up and use measured assay results to assess potency. [Evaluation](docs/evaluation.md) · [pIC50 model and training data](docs/potency.md)

## Where to start in the code

The [harness architecture guide](docs/harness-architecture.md) explains how the controller limits the search space, assigns work to agents and tools, and applies config settings and budgets across rounds.

| Path | Role |
| --- | --- |
| [scripts/run_rounds.py](scripts/run_rounds.py) | Start or resume a multi-round run and aggregate its results. |
| [Config loader](workflow_controller/__main__.py), [round controller](workflow_controller/controller.py), and [SQLite state](workflow_controller/state.py) | Follow a run from config parsing through stage orchestration, budgets, and checkpoints. |
| [Planner handoff](workflow_controller/planning.py), [strategy planner](src/strategy_planner/), and [Designer workers](workflow_controller/team_generation.py) | Build Planner context, assign parents and tools, and generate proposals through NRP. Designer prompts and API code live in [src/molecular_designer/](src/molecular_designer/). |
| [Chemistry scoring](src/chemistry_scoring/), [candidate selector](src/docking_selection/selector.py), and [docker](workflow_controller/docking.py) | Trace validity and prediction, selection and quotas, then execution of docking attempts. |
| [Round analysis](src/docking_selection/analysis.py) and [reporting](workflow_controller/reporting.py) | Follow a docking result into ranking, elites, and round exports. |
| [src/experiment_memory/](src/experiment_memory/) | Retrieve saved trajectories, lineages, and prior outcomes for agent context. |
| [src/meta_harness/](src/meta_harness/) | Support optional experiments that tune or compare campaign policies. |
| [configs/](configs/), [examples/](examples/), and [tests/](tests/) | Run recipes, fixture inputs, and regression checks. |
| [docs/](docs/), [data/](data/), and [official_results/](official_results/) | Implementation notes, research input archives, and benchmark reference artifacts. |

For an existing run, start with `multi_round_report.json`, then open the relevant `round_NNN/docking_analysis.json`, `candidates.csv`, and `agent_traces.json`. The run's `state.sqlite` holds its checkpoints. [Selection and docking outputs](docs/selection-docking.md) · [Critic and evaluation](docs/evaluation.md)

## Repository cleanup candidates

- **Local work products** include root-level trial JSONs, CSV exports, `logs/` campaign state, and `meta/` outputs. Archive research outputs with their original run IDs before removing them from the default checkout. Keep active campaign state with the run that consumes it.
- **One-off scripts and backups** include `scripts/_tmp_*`, older launch and polling scripts, and `configs/*.bak_*`. Review script-to-script references before relocating them. The empty root files `=2.7,` and `=3.1.1,` are straightforward removal candidates.
- **Benchmark and publication material** includes `official_results/`, poster source, and plotting notebooks. Package these with the research artifacts and preserve the exact inputs and paths required for benchmark reproduction or figure regeneration.

The original project proposal and pilot are documented in [Part 4](docs/part4.md) and the [live pilot report](docs/planner-critic-live-pilot.md). The [workflow diagram](docs/images/agentic-f2-lead-optimization-workflow.jpg) illustrates the original design.

## References from the slides

- Sadybekov & Katritch (2023). *Computational Approaches Streamlining Drug Discovery.* Nature 616, 673–685. [DOI](https://doi.org/10.1038/s41586-023-05905-z)
- Xia et al. (2024). *A Comprehensive Review of Molecular Optimization in AI-Based Drug Discovery.* [DOI](https://doi.org/10.1002/qub2.30)
- He et al. (2021). *Molecular Optimization by Capturing Chemist’s Intuition Using Deep Neural Networks.* [DOI](https://doi.org/10.1186/s13321-021-00497-0)
- Ye et al. (2025). *DrugAssist: A Large Language Model for Molecule Optimization.* [DOI](https://doi.org/10.1093/bib/bbae693)
