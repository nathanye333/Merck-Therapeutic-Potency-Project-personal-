# Critic comparison pilot

This pilot compares six fresh reports from two frozen F2 runs. It reads existing
molecule results without generating molecules, docking, training, or predicting again.
The original run databases are read-only. All pilot state goes in a separate SQLite file.

| Arm | Final-report context | Critic requests per case |
|---|---|---:|
| A | Initial scorecards, validation, objective and coverage | 1 |
| B | Exactly the evidence visible to C at its final request, without C's observations | 1 |
| C | Initial evidence, up to two retrieval decisions, retrieved evidence and observations | Up to 3 |

All final requests use the same Critic system prompt, candidate-specific schema,
model alias, temperature zero, and 6,000-token output allowance. Two retrieval
decisions are a ceiling, not a requirement. Requests use fresh message arrays.
Execution order is A/C/B for case 1 and C/B/A for case 2. B must follow C.
The provider's returned model identity is checked across calls.

The entire pilot has one durable ceiling: **16 requests and 500,000 tokens**.
This includes up to 10 Critic requests and six separate Evaluator requests.
Input bytes plus an envelope allowance conservatively reserve input tokens;
provider-reported usage replaces reservations only when complete. Unknown usage,
failed/invalid responses, or exceeded reservations stop the pilot. Provider
over-reporting cannot be prevented but stops subsequent dispatch. There are no
automatic retries or replacement cases. A final request can be prevented by a
remaining-budget limit; an incomplete pilot is preserved rather than hidden.

## Freeze before execution

`private_plan.json` and the SQLite experiment record contain the two full evidence
snapshots, reference checklists, hashes, implementation hashes, protocol, and
randomized anonymous report mapping. Reference checklists describe the numeric
Pareto front, potency limitations, evidence scope, parentage, and useful next actions.
They are author-prepared criteria, not medicinal-chemist ground truth.

No checklist, anonymous mapping, other arm's report, or previous audit is included
in a Critic request. B receives evidence content only, never C's generated report
or intermediate observations. The Evaluator receives one report with its trace
and available evidence, without reference labels or other reports. All six reports
are generated before auditing begins. Evaluator assessments are not blinded:
the trace reveals whether retrieval occurred.

## Review and interpret

`human_review/review.html` presents the reports in randomized label order and
includes the full evidence and prewritten checklists. `packet.json` provides the
same data for another review tool. `ratings.json` is an initially blank worksheet;
exporting again never overwrites it. Human-review rows in SQLite remain pending
until a human records ratings. No automated audit fills those ratings.

Review report quality first without opening the private plan or comparison DB:

- Count material factual claims and unsupported material claims; cite passages
  and evidence IDs in notes. An unsupported-claim rate is undefined when no
  material factual claims were made.
- Count important checklist omissions, using the full reference as the target.
  Context-dependent omissions can expose an information limit in A; do not equate
  them with fabricated claims. The audit separately checks visibility to the Critic.
- Count recommendations and those that identify a useful action, its purpose,
  and required prerequisites. Report counts and rates; verbosity alone is not quality.

After locking report ratings, inspect C's trace separately and count useful
retrievals: evidence that resolved a question or materially informed a useful
conclusion. New-evidence counts and citation counts are mechanical proxies only.
Prefer independent human review and adjudication of disagreements. The worksheet
is editable JSON; recording ratings in SQLite is currently a manual reviewer step,
not an automatic import. Notes should identify the reviewer and supporting passages.

Compare C minus A for added context plus process, and C minus B for process
conditional on C-selected context. Report case-level error/omission/actionability
differences alongside tokens and runtime. Do not collapse them into an arbitrary
weighted score. A plausible benefit means fewer important errors or omissions,
or more useful actions without new material unsupported claims; costs remain explicit.

This is one output per arm on only two related experiments. They share a seed,
target, scoring models and protocol. There is no replicate variance estimate,
general reliability claim, statistical superiority claim, or new biological evidence.
B is yoked to C's retrieval choices and cannot independently test retrieval selection.
Report wording may reveal the method even when labels are hidden.

## Commands and database views

From the repository root, prepare first, inspect the frozen protocol, then run:

```sh
.venv/bin/python -m workflow_controller.critic_comparison prepare --directory runs/critic_comparison_pilot
.venv/bin/python -m workflow_controller.critic_comparison run --directory runs/critic_comparison_pilot
.venv/bin/python -m workflow_controller.critic_comparison export --directory runs/critic_comparison_pilot
```

`run` sends the authorized requests to the configured NRP endpoint. `prepare`
and `export` are offline. Restarting reuses completed work and never resends an
uncertain request. Changing implementation after freezing requires a new pilot;
do not silently revise or relabel an existing result.

Open `runs/critic_comparison_pilot/state.sqlite` in TablePlus:

| View | Contents |
|---|---|
| `comparison_results` | Case, arm, execution status, tokens, runtime, secondary audit and pending human metrics |
| `comparison_reports` | Findings, candidate recommendations and next steps in readable columns |
| `comparison_retrievals` | Tools, new evidence, final citations, human usefulness field |
| `agent_token_usage` | Per-request tokens and context ratios for a documented exact returned model |
| `critic_audit_findings` | Evaluator warnings, evidence and affected steps |
| `critic_recommendation_reviews` | Recommendation assessments and prerequisite checks |

`summary.json` records the overall completion state and before/after source database
checks. Raw requests, responses, usage, diagnostics and citation inventories remain
in the standard trace tables. TablePlus and the summary expose method identities;
use the separate human-review packet for anonymous report review.
