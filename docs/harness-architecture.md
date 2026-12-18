# Molecular optimization harness architecture

The harness runs a budgeted search over molecular structures. The Planner chooses how to explore, Designer workers and molecular tools propose candidates, and the controller decides which candidates consume docking attempts. Scored outcomes, parent relationships, and scaffold history feed the next round. The included research presets target human thrombin (F2).

## Round lifecycle

```mermaid
flowchart TD
    C[Config, seeds, and prior rounds] --> P[Planner and plan enforcement]
    P --> D[Designer workers]
    P --> T[Molecular tools]
    D --> G[Merge, validate, and deduplicate]
    T --> G
    G --> S[ChemProp scoring]
    S --> A[Docking allocation]
    A --> V[DOCKSTRING docking]
    V --> R[Analysis, elites, and optional Critic]
    R --> P
```

[`scripts/run_rounds.py`](../scripts/run_rounds.py) advances the round number on one run ID. [`workflow_controller/__main__.py`](../workflow_controller/__main__.py) resolves config paths and builds component adapters. [`controller.py`](../workflow_controller/controller.py) runs and checkpoints the stages. The adapter contracts define the generator, chemistry screen, predictor, selector, and docker interfaces. [Component contracts](../workflow_controller/contracts.py)

1. **Plan.** The controller builds a request from the objective, seeds or elites, previous results, configured limits, and remaining budget. Planner rules and the strategist assemble the plan. The optional LLM overlay proposes strategy adjustments and worker instructions. Code validates and clamps requests, then assigns parents, search modes, and tool budgets. [Planner integration](../workflow_controller/planning.py) · [LLM overlay](../src/strategy_planner/soft_llm.py) · [Enforcement](../src/strategy_planner/enforce.py)
2. **Propose.** Designer workers receive parent or seed context and an edit brief. Enabled tools add transformations, recombinations, or alternate starting points. The controller merges their outputs under `round.max_proposals`, retaining provenance such as parent IDs and the generation source. [Designer orchestration](../workflow_controller/team_generation.py) · [Tool execution](../src/strategy_planner/tool_executor.py)
3. **Screen and score.** RDKit parses and canonicalizes structures. The harness checks configured chemistry limits and deduplicates candidates. ChemProp assigns a predicted docking score to eligible candidates. The QED-pen path also computes RDKit QED and uses it in the predicted objective for relevant selection routes. [Chemistry and scoring](../src/chemistry_scoring/README.md) · [Scoring adapter](../workflow_controller/team_scoring.py)
4. **Select and dock.** Policy-specific reserves and the portfolio selector allocate the available slots. The portfolio considers predicted score, novelty, diversity, and search mode. Reference membership, similarity, scaffold caps, and dockability affect eligibility and batch capacity. The controller docks the resulting shortlist and records each attempt. [Selector](../src/docking_selection/selector.py) · [Batch allocator](../src/docking_selection/batch_allocator.py) · [Docking adapter](../workflow_controller/docking.py)
5. **Analyze and feed back.** Analysis ranks completed docks under the run objective, updates the elite archive, and records parent gains, scaffold coverage, and prediction disagreements. Optional Critic and audit stages produce feedback that the Planner can consume when configured. [Round analysis](selection-docking.md#3-after-docking-ranking-elites-and-metrics) · [Critic integration](planner-critic-integration.md)

## How the harness controls the search space

| Control | Effect |
| --- | --- |
| Starting structures and retrieval | `round.seeds` or `round.seeds_file` defines the starting pool. `dockstring_dataset` can supply a novelty reference and baseline context. With reseeding or scaffold retrieval enabled, it can also supply search starting points. In-run elites and archives allow good candidates to become future parents. |
| Search modes | `local` explores edits around a parent. `diverse` uses broader seed or structural variation. `explore` opens new scaffold directions, including de novo proposals and, when enabled, scaffold redesign from a measured parent. A proposal can retain a parent ID while belonging to an exploration route. |
| Chemistry gates | The `limits` block sets molecular weight, heavy-atom, and rotatable-bond bounds. Worker assignments can specify a parent similarity band or structural features to retain. Configured SMARTS bans, QED floors, and redesign validation can narrow particular routes. |
| Batch diversity | `selection.max_similarity`, `selection.max_per_scaffold`, `selection.scaffold_cap_modes`, and `selection.mode_allocation` control concentration in the docking batch. The elite archive has separate similarity and scaffold controls in `analysis`. Dedicated reserves can apply route-specific limits. |
| Feedback and plateaus | The controller tracks rounds since improvement (RSI), including distinct run-best and parent-improvement signals. Depending on the config, it can shift from local refinement to escape, allocate slots to measured near-hits, rotate candidate sources, and retire unproductive parent trials. A Planner stance or an escape trigger can affect slot allocation independently of the overall docking budget. |

### Objectives and accounting

| Setting | What to compare |
| --- | --- |
| `optimization_metric.kind: docking` or the default metric | Minimizes the raw docking score in kcal/mol in the F2 presets. |
| `optimization_metric.kind: f2_qed_pen` | Minimizes `raw docking + weight × (1 − QED)`. The redesign preset uses weight `10` and reports the combined score in `kcal/mol_eq`. |
| `planner.soft_threshold` | A search-policy target interpreted in the run's objective units. |
| `analysis.success_score_threshold` and `analysis.require_*` | Reporting criteria for qualifying candidates. Review these separately from the Planner target and the CLI stop settings. |

ChemProp predictions, raw docking, the combined QED-pen objective, and optional predicted pIC50 have distinct meanings. Use the objective to judge search progress. Use raw scores, QED, candidate structures, and poses to understand what drove the result. Predicted pIC50 is a separate model output when the `potency` block is configured. [Metric implementation](../src/docking_selection/optimization_metric.py) · [pIC50 workflow](potency.md)

## Agents and tool controls

| Component | Responsibilities and limits |
| --- | --- |
| Strategy Planner | Supplies search stance, parent preferences, worker instructions, and tool requests. The rules and enforcement layer applies worker, tool, and policy limits. `planner.use_llm` controls whether the LLM contributes to planning. |
| Molecular Designer | Proposes structures through NRP for its assigned seed and search mode. `generation` config controls the model, temperature, attempts, and token limits. `planner.n_workers` and `planner.n_per_worker` shape planned generation. `generation.max_workers`, when set, controls concurrent calls. |
| Critic and audit | Optional `evaluation` settings enable the Critic, its evidence context, and audit or investigation. `planner.use_previous_critic` controls whether previous Critic output is used by the Planner. See the two-round smoke config for a bounded integration example. |
| Experiment Memory | `planner.use_experiment_memory`, `generation.use_designer_memory`, and `evaluation.use_trend_memory` enable role-specific historical context. `planner.allocation_memory_enabled` adds parent and docking-allocation history to supported planner paths. [Memory settings](memory-retrieval.md) |

| Tool family | Examples | Purpose |
| --- | --- | --- |
| Local transformations | `enum_edits`, `mmp_edits`, `aza_scan`, `halo_migrate`, `ring_contract`, `rxn_explore` | Generate analogs or structural variants around eligible parents. |
| Recombination and mutation | `brics_crossover`, `brics_replace`, `selfies_mutate`, `ga_mutate` | Expand the proposal pool with fragment or structure edits. `qed_graphga_escape` is a separate optional controller route. |
| Retrieval and reseeding | `scaffold_hop_retrieve`, `pick_dockstring_seeds` | Find alternate scaffolds or seed parents from configured reference data. |
| Filtering | `pose_filter` | Filter proposals when enabled and applicable. It does not generate candidates. |

The planner's tool table is defined in `tool_plan.py`. Enable flags and plateau gates determine which tools are available. For budgeted tools, the per-tool `*_max` takes precedence over `*_n` when the cap is constructed. `max_tool_fraction` limits the aggregate planned budget for generator tools. The controller also enforces the merged proposal cap, and screening and deduplication determine the number of distinct eligible proposals. Tool quotas are proposal budgets. Docking slots are allocated separately. [Tool names, caps, and defaults](../src/strategy_planner/tool_plan.py)

## Config and hyperparameter map

| Config block or flag | What to tune | Where to inspect the effect |
| --- | --- | --- |
| `round`, `--rounds`, `planner.max_rounds` | Set `target`, `seed`, `seeds_file`, `max_proposals`, and `dock_seed_baseline` in `round`. `--rounds` schedules rounds for one invocation. `planner.max_rounds` supplies the planning horizon. | `config.json`, `candidates.csv`, `summary.json` |
| `round.docking_budget`, `round.docking_budget_scope`, `round.docking_batch_size` | Attempt budget across the run or per round, plus the base per-round shortlist ceiling. `docking.max_workers`, `num_cpus`, and timeouts control execution of those attempts. A failed attempt can still consume budget. | `summary.json`, `docking_results.csv`, `docking_analysis.json` |
| `limits`, `dockstring_dataset`, `scoring`, `potency` | Chemical eligibility, the reference pool, the scoring checkpoint and matching metadata, and any optional pIC50 bundle. Keep these fixed when comparing planning policies. | `candidates.csv`, round `config.json`, analysis notes |
| `generation`, `planner.n_workers`, `planner.n_per_worker` | Candidate supply, variation, parallelism, retries, and token limits. `generation.api_key_env` specifies the environment-variable name for the NRP credential. | `round_spec.json`, `agent_traces.json`, generation usage |
| `selection.weights`, `mode_allocation`, `mode_quality_top_fraction` | Balance predicted potency, diversity, and novelty. Adjust mode quotas and the fraction of each mode eligible under a quality gate. | `docking_analysis.json` under `selection` and `per_mode` |
| `planner.plateau_deepen_max_rsi`, `escape_*`, `qed_plateau_*` | Tune when a stale run changes strategy, how many slots to reserve for escape or measured follow-up, and whether a policy can raise effective docking caps. | `docking_analysis.json` under `selection` and `improvement` |
| `analysis.elite_size`, `niche_similarity`, `elite_max_per_scaffold`, `improvement_epsilon` | Tune the archive size, redundancy, and what counts as a measured improvement. `--interrupt-rsi` can stop a run early after a specified stall. | `elites.json`, `docking_analysis.json`, `multi_round_report.json` |
| `evaluation`, `planner.use_previous_critic` | Enable assessment and control whether prior audited feedback informs planning. | `critic_scorecard.json`, `agent_traces.json`, and evaluation reports |

Selection uses the effective batch and remaining budget after controller policy is applied. An eligible escape policy can override the base batch and attempt budget. The configured ChemProp ceiling settings can also raise the batch size within the attempt budget. The QED plateau split has a dedicated allocation path, and pure F2 can cap slot requests by available scaffold capacity when `--underlimit-followup` is active. Inspect the recorded `batch_allocation` to see what actually happened. [Escape policy](../src/strategy_planner/escape_budget.py) · [Round config](../workflow_controller/contracts.py)

## Which preset to start from

| Preset | Search behavior |
| --- | --- |
| [Offline demo](../configs/demo.json) | Fixture proposals and synthetic scoring. Use it to learn the controller and output layout. |
| [Two-round F2 live smoke](../configs/week10-f2-live-smoke.example.json) | Two planned rounds and three total docking attempts including a seed baseline. Exercises live generation, scoring, docking, and role-specific memory with a small budget. |
| [Raw F2 under-limit](../configs/team-planner-critic-f2-dockstring-underlimit-soft13.json) | Raw objective, hard MW 200–500, heavy atoms ≤36, and rotatable bonds ≤8. Starts at 15 docks per round with a configurable 30-attempt escape budget. `--underlimit-followup` adds measured-parent follow-up and scaffold-supply-aware allocation. `generation.api_key_env` is `NRM_LLM_API_KEY_TWO` in this preset. |
| [QED-pen scaffold redesign](../configs/team-planner-critic-f2-qed-pen-in-run-scaffold-redesign.json) | QED penalty weight `10`, broader hard chemistry bounds, and a base 15 docks per round. Enables in-run scaffold redesign and near-hit follow-up. The plateau branch starts at RSI `7`, with up to four escape reservations and five follow-up reservations subject to capacity. The preset disables GraphGA, scaffold retrieval, and dataset reseeding. |

Use [the README launch commands](../README.md#f2-research-runs) to start or resume a run. Save config variants beside the original when using relative paths for seeds and model files. To transfer the workflow to another target, check the target-specific model, receptor assets, endpoint, seeds, reference data, and planner policies together.

## Trace a decision from config to result

1. Open `runs/<run_id>/round_NNN/config.json` for the recorded config, then `planner_request.json`, `strategy_decision.json`, and `round_spec.json` for the context, strategy, and final worker assignments.
2. Check `agent_traces.json`, tool artifacts such as `enum_edits.json`, and `candidates.csv` for proposal origin, parent IDs, screening outcomes, predictions, and selection reasons.
3. Check `docking_results.csv` and `docking_analysis.json` for completed measurements, budget use, prior best, and parent or scaffold outcomes. Use `multi_round_report.json` for trajectory comparisons once the driver has completed.
4. Keep the full run directory when transferring or resuming a run. `state.sqlite` stores the stage ledger. Round artifacts also carry planner context, tool outputs, and saved requests or responses used during recovery. [Persistence and recovery](part4.md#persistence-and-recovery)

For a search-policy comparison, hold the start set, objective, docking protocol, and budget fixed. Track completed docks alongside the best score per round. Use the screening and selection records to distinguish a shortage of valid proposals from a shortage of docked candidates.
