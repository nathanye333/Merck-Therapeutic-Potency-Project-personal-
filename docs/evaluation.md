# Multi-metric evaluation and results Critic

For the optional multi-hop Critic and independent process Evaluator, see
[Recorded investigation and audit](critic-investigation.md). Existing configurations
retain the single-request Critic. The new example is
`configs/team-potency-investigation.example.json`.

The optional evaluation stage runs after a round has saved its scientific results.
It also works on an existing SQLite database without initializing generation,
docking, or model inference. These are supplemental research reports; evaluation
does not change the docking selector, docking ranking, budget, elites or hit counts.

```json
"evaluation": {
  "method": "exploratory_pareto",
  "context": {
    "history_rounds": 5,
    "neighbors_per_molecule": 3,
    "max_chars": 60000,
    "dataset_dir": "../models/f2_pic50/dataset_v1",
    "documents": ["../docs/critic-project-context.md"]
  },
  "critic": {"model": "qwen3-small", "max_output_tokens": 6000}
}
```

Omit `critic` to produce a deterministic report without network access. Omit
`evaluation` to retain the existing pipeline behavior. The potency example config
enables both evaluation and the Critic. A new Critic request goes to the existing
NRP endpoint, with temperature zero, one attempt and no SDK retries.

## Interpretation

The comparison uses the same three objectives for every complete, eligible row:
lower F2 docking score in kcal/mol, higher QED, and lower SA score. A row is on the
Pareto front when no other row is at least as good on all three and strictly better
on one. Exact, unrounded numerical values are used. Equal vectors do not dominate
each other. This is a numerical shortlist, not a significance test; even a tiny
numerical difference can affect front membership. No weighted score is calculated.

The explicit seed baseline participates as a reference, never as a new candidate
or discovery. Filtered/invalid/duplicate proposals are excluded. A missing,
failed, synthetic, or incompatible docking result, or missing QED/SA descriptor,
makes a row incomplete rather than assigning it zero or treating it as a winner.
All comparison rows must have the same complete objective set. Missing pIC50
does not exclude a row, because pIC50 does not determine the shortlist.

Predicted pIC50 remains supporting only in this policy version, even if its
applicability flag improves. Its model ID, model deployment status, applicability,
ensemble disagreement, nearest-training similarity and available validation
report remain visible. Neither model agreement nor a successful calculation
establishes biological activity. Comparisons against the seed use matching units,
directions and the same potency model. Positive deltas mean numerical improvement.

## Critic contract and limits

The Critic receives code-computed scorecards, policy, warnings and model validation.
With `evaluation.context`, it also receives the local evidence described below.
All context is data, never instructions. It returns schema-validated findings,
one review per candidate and suggested
next steps, with references to evidence IDs in the saved request. Candidate IDs,
evidence IDs, completeness and shortlist recommendations are checked in code.
The Critic cannot promote a dominated/incomplete molecule, change numerical data,
declare a validated hit, invoke tools, or start another round.

Prose remains model-generated interpretation: schema and reference checks do not
prove that every sentence is scientifically correct. Human review is required.
Markdown exports escape model-generated markup. The report's experimental-evidence
limitation is written by code and cannot be removed by the model.

The request is reserved in SQLite before the network call. A completed response is
reused; failed or interrupted/uncertain requests are not automatically retried.
Changing evidence, model settings, prompt or implementation creates a different
report identity, which may make a new request when explicitly run. No artificial
cache-busting retry is used. Numerical results remain available if the Critic fails.

## Expanded local context

The optional context collector prepares a bounded evidence packet before the Critic
call, without model inference, new docking, web access or independent agent tools.
Omitting `context` retains snapshot-only behavior. An empty context object enables
the defaults: five prior rounds, three training neighbors per molecule and a
60,000-character budget for **additional context**, excluding the scorecards/schema.

| Evidence | Included information and limits |
| --- | --- |
| Objective and protocol | Saved round target, seeds, budgets, screening constraints, search mode, docking settings and receptor/tool hashes. |
| Designer | Hypothesis, explicitly recorded parent ID, molecular properties, selection reason and up to ten saved seed requests. Hypotheses and quoted instructions are unverified context. |
| Same-run history | Up to five earlier rounds by default; at most twenty attempts and twenty proposals per round, plus up to three findings and next steps from the most recent completed Critic for that round. Future rounds are excluded. |
| Training neighbors | Up to three nearest training structures for each evaluated molecule, with Morgan/Tanimoto similarity and model provenance. No validation/test structures are retrieved. |
| Experimental neighbor evidence | When `dataset_dir` is supplied, hash-matched dataset/splits supply curated pIC50 aggregates, compound IDs, assay IDs, document IDs and replicate spread. These are neighbor activities, not candidate activities or raw assay records. |
| Docking artifacts | Local SDF hash, reported and parsed pose counts, atom counts and finite-coordinate checks for up to twenty records per molecule. Only files inside the run are read. This does not inspect receptor interactions, clashes or binding quality. |
| Project notes and paper excerpts | Up to six explicitly configured `.md`/`.txt` files, first 4,000 characters each, with file hashes and truncation counts. The included project brief is editable; no full conversation is copied. |

Paths resolve relative to the configuration file. Dataset and split hashes must
match the active potency model; its training partition must exactly match the
validated training reference. A mismatch fails before a Critic request. Without
the dataset, neighbors may still be included but experimental labels are absent.

`context:coverage` states missing sources, configured limits and evidence omitted
by the character budget. Entries are admitted in objective, Designer, history,
training, pose and document order. Missing context never means a public record
does not exist. A fresh round with no predecessors reports zero earlier rounds.
No other run databases are searched automatically. Paper excerpts must be supplied
explicitly; citation IDs in a training record are not a claim that a paper was read.

Every included item has a `context:` evidence ID and source information. Changed
context or collector code creates a new Critic request identity; it does not
change the mathematical shortlist. The Critic must cite at least one contextual
item, and every cited ID must exist. Citation validation still does not establish
that a model's interpretation is correct.

## Saved records and TablePlus

- `round_evaluations`: immutable policy, input snapshot, model validation and output.
- `molecule_evaluations`: per-proposal eligibility, scores, parent deltas and reasons.
- `evaluation_active`: current report for each round; older versions remain saved.
- `critic_reports`: request, response, usage, status and redacted error type.
- `molecule_evaluation_results`: readable round-specific scorecards including the seed.
- `critic_findings` and `critic_candidate_reviews`: readable, cited Critic output.
- `critic_token_usage`: provider-reported input/output/total tokens and context utilization for every saved Critic attempt, including older versions and failures.
- `critic_model_context_limits`: dated, sourced context limits keyed by endpoint and exact returned model.

### Token usage in TablePlus

Open `critic_token_usage` for one row per actual Critic request. `input_tokens`
includes the whole prompt received by the model: instructions, schema, scorecards
and any expanded context. It is the provider's `usage.prompt_tokens`, not a
character-based estimate. The view calculates:

```text
input_context_ratio = input_tokens / context_window_tokens
input_context_pct   = 100 * input_context_ratio
total_context_pct   = 100 * total_tokens / context_window_tokens
```

`output_tokens` and `total_tokens` come from the saved provider response.
`max_output_tokens` is the requested output allowance, not tokens actually used.
The current known limit is NRP's advertised 1,000,000-token window for the exact
returned model `Qwen/Qwen3.8-27B`, verified on 2026-10-12 from the
[NRP model catalog](https://nrp.ai/documentation/userdocs/ai/llm-managed/models/).
The view shows this provenance; it is not a live measurement of server capacity.
An unknown returned model/endpoint gets a NULL denominator and NULL ratios, even
if its requested alias is `qwen3-small`. Catalog entries are not silently replaced.

Missing counts stay NULL. Previews have not been received by the provider, so they
do not appear as API usage. Reserved/interrupted attempts with no response show
unavailable usage. Failed Critic validation can still have measured usage, which
remains visible. Cached report reuse does not create another row or charge count.
Percentages indicate window occupancy, not reasoning quality or useful evidence.

New evaluation databases include this view automatically. To add it to an existing
database without running an evaluation, docking, inference or another Critic call:

```sh
.venv/bin/python -m workflow_controller.critic_usage \
  --database runs/team_f2_seed_baseline_potency/state.sqlite
```

The existing `molecule_results` view also gains evaluation fields after applying
`examples/readable-views.sql`. Use `molecule_evaluation_results` for historical
round-specific reports and rejected proposals, including invalid structures with
no molecule ID. Future-round docking attempts cannot enter an earlier snapshot.
Changing an input/model/policy produces a new immutable evaluation version.

Exports in `round_001` are `multi_metric_evaluation.json/.md` and
`critic_report.json/.md`. The JSON preserves full precision and evidence; the
Markdown table rounds only for readability.

## Evaluate an existing run

```sh
.venv/bin/python -m workflow_controller.evaluation \
  --database runs/team_f2_seed_baseline_potency/state.sqlite \
  --round-id 1 --config configs/team-potency.example.json
```

This reads only evaluation settings and the optional potency bundle for validation
metadata. It uses the existing saved predictions; no molecule generation, prediction
or docking is repeated. The database must already exist. The shared run lock
prevents concurrent controller/review modifications. Only the required NRP key is
loaded through the project's dotenv credential reader; it is never written to reports.

Append `--critic-preview` to save `critic_request_preview.json` without making any
network request or reserving a Critic attempt. The database is opened read-only;
existing evaluations, active views and Critic exports stay intact. This includes the exact destination,
prompt, model settings, molecular structures, scorecards and validation evidence
that would be sent. Credentials are never included. `critic_evaluation_preview.json`
holds the preview's numerical snapshot; `critic_context_preview.json` holds the
expanded context when configured. A preview does not appear as a new result in
TablePlus. A subsequent live run saves the exact outbound context inside
`critic_reports.request`, alongside its context identity and resulting response.

Tests cover directionality, ties, missing values, incompatible endpoints, parent
counts, nonparticipation of pIC50, historical snapshots, append-only versions,
cache replay, failed/uncertain requests, invalid evidence references and controller
resume without repeating scientific work, context citations, same-run history,
training-only retrieval, source hash mismatches, artifact path containment,
context limits and read-only previews.
