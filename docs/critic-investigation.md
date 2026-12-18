# Recorded Critic investigation and independent audit

The optional investigation runs on saved round results. It does not generate molecules,
run docking, retrain potency models, change the Pareto shortlist, or start another round.
The numerical evaluator is still deterministic. A separate model request audits the
Critic's use of evidence and its conclusions.

```mermaid
flowchart LR
    S[Freeze scorecards and local evidence] --> C[Critic asks a question]
    C --> R[Controller retrieves allowed saved evidence]
    R --> C
    C --> F[Final cited critique]
    F --> K[Automatic execution and evidence checks]
    K --> A[Independent Evaluator request]
    A --> D[SQLite results and human review]
```

## Enable and preview

`configs/team-potency-investigation.example.json` retains the current round, model and
context settings and adds:

```json
"investigation": {
  "max_hops": 4,
  "max_total_tokens": 400000,
  "max_hop_output_tokens": 2000,
  "max_input_bytes": 60000,
  "max_audit_input_bytes": 120000,
  "auditor": {"model": "qwen3-small", "max_output_tokens": 4000}
}
```

This block belongs inside `evaluation`, alongside `critic` and `context`. It is opt-in.
The Critic's final output limit remains `evaluation.critic.max_output_tokens` (6,000
in the example). Four decision requests, one final request and one audit request give
an absolute ceiling of **six API requests**. A decision may finalize early. Zero hops
is supported for auditing a single final response. The auditor model is configured
independently, using the same NRP endpoint and credentials. A fresh request is process
separation, not evidence of statistically independent model errors.

`configs/team-potency-investigation-smoke.example.json` uses two hops, for a maximum
of four requests. This smaller configuration was used for the corrected live trial
after the initial two-request trial exposed ambiguous field/citation instructions.
The original failed trials remain in the ledger. Those first two trials used six
requests in total. A separately authorized validation uses this two-hop configuration
with a four-request ceiling; no failed request is automatically retried.

```sh
.venv/bin/python -m workflow_controller.evaluation \
  --database runs/team_f2_seed_baseline_potency/state.sqlite \
  --round-id 1 --config configs/team-potency-investigation.example.json \
  --critic-preview
```

The database is opened read-only. `round_001/critic_investigation_preview.json` contains
the exact first outbound request, available evidence, audit prompt/schema, destination
and limits. Adaptive later requests cannot be known before earlier responses arrive;
each exact request is saved before it is sent. Remove `--critic-preview` to execute.
The existing run lock covers the investigation and audit.

## Evidence and stopping

The initial prompt contains scorecards, numerical policy, model validation, research
objective and coverage limitations. The Critic may request one read-only operation per
hop: training neighbors for a molecule, Designer context for a molecule, prior rounds,
docking-artifact summaries, configured document excerpts, or validation/provenance.
These operations select from the original frozen, hashed context packet. They cannot
read arbitrary files, execute SQL or shell commands, browse the web, or run experiments.
History is restricted to earlier rounds in the same run. Existing collection limits
and omissions still apply. No hidden reasoning trace is requested: recorded observations
are short, cited explanations intended for inspection.

The loop stops on readiness, the hop cap, no newly retrieved evidence, or a budget/error
condition. It reserves room for final synthesis and the audit before allowing another
hop. An unavailable source is recorded, not invented. Requests are reserved durably
before networking. Completed responses are reused; a persisted but unparsed response
can be validated on restart. Failed or uncertain requests are never automatically
retried, including the Evaluator. Changing inputs/configuration/code creates a new
identity; it is not a retry mechanism.

Token reservations use UTF-8 input bytes plus a 4,096-token envelope allowance and the
requested maximum output. They are conservative dispatch guards, **not measured token
counts or a universal tokenizer guarantee**. Actual usage comes from the provider.
Unknown/inconsistent usage retains its reservation and stops further dispatch. Provider
usage above a reservation is flagged and stops dispatch. Input byte limits and output
allowances also bound payloads. Oversized audit packets are marked incomplete; they
are never silently truncated into a passing audit.

## What is checked

Code validates schemas, allowed retrieval arguments, evidence IDs and their visibility
at each step, every candidate review, Pareto eligibility, request/hop/token limits,
retrieval integrity and completion. It recomputes the saved numerical evaluation,
including baseline deltas, and compares it to the immutable scorecards. It does not
claim to prove the truth of unrestricted model prose.

The independent Evaluator receives original evidence (including sources the Critic did
not request), the full recorded trace, final critique and code checks. Shared prompts,
schemas and evidence are supplied once; per-step references and request hashes let the
original requests be reconstructed without repeatedly copying identical evidence.
The raw requests and responses remain in SQLite. Missing evidence cannot retroactively
support a claim the Critic made without seeing it.

The Evaluator assesses relevance, unsupported assertions, missed limitations, wasted
steps and useful next actions. It reviews each final finding exactly once and cites
evidence and affected steps for audit findings. Its verdict is `acceptable`,
`needs_review`, `unsupported`, or `incomplete`. A failed/incomplete process cannot be
accepted; a contradictory or malformed audit is recorded as incomplete, without retry.

`supported_finding_rate` is supported final factual findings divided by all reviewed
final factual findings, including uncertain and unsupported ones. Pure recommendations
are excluded; an empty denominator is NULL. This is a **model judgment about findings**,
not measured scientific accuracy or an atomic-claim accuracy estimate. Candidate
recommendations and next steps are also reviewed, but are outside that rate. Fixture
tests are regression tests, not expert calibration. Human review remains necessary.

Rubric version 2 additionally requires separate checks of potency claims, experimental
evidence scope, synthesis claims, and uncertainty claims. An unresolved concern or an
unassessable claim cannot accompany an `acceptable` verdict. The audit also assesses
six explicitly synthetic control statements, including unsupported overclaims and
qualified statements. Expected labels stay in local code and are not sent to the model.
The control score is separate from support for the Critic's actual findings. If an
otherwise acceptable audit misjudges a control, code preserves its `model_verdict`
and sets the effective verdict to `needs_review`. These authored policy checks do not
establish expert calibration or general scientific accuracy. Historical version 1
audits keep their original contract and are not regraded as version 2.

Rubric version 3 adds a code-computed `citation_inventory` to the audit packet.
It lists exact citations across findings, candidate reviews and next steps, together
with catalog availability, successful request visibility, retrieval steps and final
Critic visibility. The requirement is at least one context citation anywhere in the
report, not a citation from every available context source. Initial evidence can be
provided without a retrieval. The inventory is recomputed from the saved report and
trace when the audit is validated; the model cannot edit these facts.

Audit findings must include `citation_claims`, with a kind (`no_context_citations`,
`not_cited`, `not_provided`, `not_retrieved`), report/section scope and target IDs.
The `coverage` category requires at least one mechanical claim. Semantic concerns
about relevance or integration use other categories and can have an empty list.
Code checks each structured claim and preserves its matching citations and evidence
state. Contradictions and unassessable claims require review. The raw model response,
original `model_verdict`, and effective verdict remain separate; a contradicted warning
is never silently removed or used to upgrade a verdict to acceptable. A missing report
or failed trace cannot establish absence. These checks cannot prove unrestricted prose
is truthful or that a citation scientifically supports its surrounding statement.

Rubric version 4 keeps the citation inventory, structured absence checks and four
scientific checks, but removes synthetic controls and regression snippets from the
live request and response schema. Versions 1–3 retain their historical validators
and results. Version 3 put seven snippets and six controls in the same audit request;
a saved live response incorrectly used real-report facts to judge a snippet. Naming
snippets “isolated” in a prompt did not create request isolation.

## Recommendation reviews (rubric 5)

Version 5 retains report-only audit requests and adds explicit recommendation reviews.
Factual finding reviews distinguish observed results, interpretations and proposed
actions. Every candidate action and next step has an exact `report_ref`, execution
scope, assessment, explanation, original evidence IDs and relevant prerequisites.
Every audit finding identifies its affected report passage(s). Non-useful recommendation
assessments must link to a warning/error finding; missing links require review.

A proposed next step is evaluated as future work unless its stated scope makes it
part of the current run. Having pose files does not mean their interactions have been
analyzed. Missing receptor coordinates or tools can be prerequisites for useful future
follow-up; they do not automatically make that follow-up redundant or impossible.
Immediate execution under unavailable inputs or explicit tool constraints needs a
prerequisite-resolution plan. Useful recommendations can still contain unsupported
factual rationales; those remain subject to the ordinary evidence checks.

`recommendation_inventory` preserves exact report passages and scoped work records.
It projects completed model requests, pose-file integrity checks and computational
scorecards from original statuses. It never infers completed interaction analysis or
experimental activity from file existence. A redundancy judgment requires completed
work IDs, their original evidence citations, and an equivalence rationale. Code verifies
those references and completion statuses. It does **not** prove that the work answers
the same question for the same inputs; that remains a model/human judgment. Missing
work entries do not establish that no relevant work exists elsewhere.

To preview the three new isolated recommendation cases plus a real-report re-audit:

```sh
.venv/bin/python -m workflow_controller.critic_isolation \
  --database runs/team_f2_seed_baseline_potency/state.sqlite \
  --source-investigation investigation_6defe990e20526cf9213fb1a \
  --suite recommendations
```

Add `--execute` to run up to **four** requests. The cases cover useful future pose
analysis, genuinely duplicated completed analysis, and immediate analysis lacking
prerequisites. Each receives only its own recommendation, evidence and scoped work
inventory, using the same recommendation rules as the real audit. Authored expected
labels remain local. The real audit receives no cases, labels, test results or earlier
Evaluator response. The three cases use 1,300 output tokens each; the real audit uses
at least a 6,000-token output allowance. All four fit a 160,000-token conservative
reservation ceiling; input guards, durable reservations, unknown-usage stopping and
no-retry behavior remain in force. This is a bounded check, not general calibration.

`case_checks_passed` requires both the authored assessment label and mechanically
valid work/prerequisite references. Exact labels, false warnings, missed problems and
uncertainty counts remain separate. These outcomes do not determine the real-report
verdict. `recommendation_checks.status=references_verified` means only the declared
references/fields passed code checks. Raw responses and original model verdicts are
preserved; code can downgrade an acceptable verdict to needs_review, never promote
one by deleting a warning. Historical rubric 1–4 audits retain their original contracts.

## Separate citation checks and a saved-report re-audit

Preview the three-request verification without sending anything:

```sh
.venv/bin/python -m workflow_controller.critic_isolation \
  --database runs/team_f2_seed_baseline_potency/state.sqlite \
  --source-investigation investigation_6defe990e20526cf9213fb1a
```

Add `--execute` to send at most three requests: the citation-present snippet, the
citation-absent snippet, then the saved real report. The first two each contain one
case, a small schema and shared evidence-support rules. Their citation inventories
are explicitly complete for the report described by that case. They receive no real
report, other cases, labels or earlier responses. The real audit receives the saved
Critic report, original evidence, Critic trace, original prompts/schemas, recomputed
execution checks and citation inventory. It receives no synthetic cases, test results
or prior Evaluator response. All three use the saved auditor model. This does not
rerun the Critic, molecular generation, docking or potency prediction.

Code verifies exact request envelopes and two-message boundaries before dispatch.
The live packet is built from an explicit allowlist of original source fields; it is
not copied from the old mixed audit request. Each request is durably reserved and its
raw response/usage recorded before validation. The existing no-retry and unknown-usage
stopping rules apply, including after interruption. A three-call ceiling and 160,000
conservatively reserved tokens bound the verification. Changing code/input produces a
new session identity; this must not be used to bypass a failed request's no-retry rule.
Repeated execution with unchanged inputs reuses saved work. Run locking prevents two
concurrent local runs. Preview opens SQLite read-only and writes an inspectable JSON
file under `evaluator_isolation/<session_id>/preview.json`.

`evaluator_isolation_sessions` and `evaluator_isolation_calls` store these requests
separately from historical investigations/audits. Full source hashes, requests, raw
responses, validated results and token usage are exported under the session directory.
The two case results are compared with local authored labels, reporting false warnings,
missed problems, uncertain answers and exact matches. Uncertain counts as flagged,
but not as an exact label match. These two examples cannot establish general accuracy.
Their scores neither upgrade nor downgrade the independent real-report verdict.
Always inspect both evaluator-check results and the report audit. Historical rubric-3
benchmark gates remain historical; they are not applied to new live audits.

Failures now have a stable code and readable explanation in `critic_steps`. Local
schema diagnostics retain field paths and error types, excluding raw values and
provider exception text. Transport diagnostics retain up to eight known exception types
along the explicit cause or unsuppressed context chain, numeric OS error codes and HTTP
status when available. They exclude messages, arbitrary class names, request URLs,
headers, bodies and tracebacks. `failure_category`, `cause_type`, `os_errno` and
`http_status` are separate columns in `critic_steps`; `error_details` holds the bounded
chain and its completeness marker. A category describes the observed failure, not a
proven root cause. `cause_type` is the deepest recorded exception, which may be bounded
by a cycle/depth limit. Missing details remain unknown; no automatic retries or budget
changes are introduced. New diagnostics are also visible to the independent Evaluator.
To add explanations for previously failed calls without altering their original
requests, responses, status, or audit verdict, run:

```sh
.venv/bin/python -m workflow_controller.critic_diagnostics \
  --database runs/team_f2_seed_baseline_potency/state.sqlite
```

This adds records to `critic_call_diagnostics`, marked
`retrospective_current_validator`. It makes no network request and does not retry
or accept a previously rejected response. A current validator may differ from the
original; these supplemental explanations explicitly record that provenance.
Historical transport exceptions cannot be reconstructed from `APIConnectionError`
alone. Existing diagnostics are preserved; backfilling a call with no saved response
marks its underlying exception chain unavailable instead of inventing a cause.

## Readable SQLite views

| View | Use |
| --- | --- |
| `critic_runs` | Legacy and new runs, stop reason, calls, hops, token totals, execution checks, audit status/verdict. |
| `critic_steps` | One row per request: question, observations, retrieval, new evidence, time, tokens and failures. |
| `critic_audit_results` | Separate execution status and quality judgment, support rate, summary and incomplete reason. |
| `critic_audit_findings` | Evaluator issues, severity, evidence, affected steps, structured citation claims and review status. |
| `critic_citation_inventory` | Available evidence, when it was provided/retrieved, final visibility and exact report citation locations. |
| `critic_citation_checks` | Evaluator claim, scope, targets, code result, matching citations/evidence state and review status. |
| `critic_evaluator_regressions` | Historical rubric-3 cases embedded in old audit requests; not new isolated checks. |
| `critic_scientific_checks` | Four required scientific checks, with explanations and citations. |
| `critic_evaluator_controls` | Historical synthetic control assessments and gate. |
| `evaluator_isolation_results` | One row per new isolated request: case or real audit, assessment, status, tokens, context ratios and errors. |
| `evaluator_case_results` | Test-case assessments and local error classification only. |
| `evaluator_reaudit_results` | Saved real-report audit, scientific checks and citation-check outcome only. |
| `evaluator_recommendation_reviews` | Re-audit recommendation, exact original rationale, assessment, prerequisites, work references, code checks and linked warning indices. |
| `critic_recommendation_reviews` | The same recommendation fields for ordinary investigation audits. |
| `evaluator_reaudit_findings` | Issues raised by the new real-report audit. |
| `evaluator_reaudit_citation_checks` | Code checks of the re-audit’s structured citation claims. |
| `critic_investigation_findings` | Final Critic findings with evidence IDs. |
| `critic_investigation_candidates` | Final candidate recommendations and rationale. |
| `agent_token_usage` | Per-request input/output/total tokens and context-window ratio for both roles. |
| `agent_usage_totals` | Aggregate request/token counts by investigation and role. |

Context percentages are per request and are never summed. The denominator is the
dated known limit for the exact returned model; an unknown model has NULL percentages.
Replay rows are explicitly labeled simulated and kept out of the live database in
verification. NULL usage is not zero. Known partial totals and complete totals are
separate. Token occupancy measures resource use, not reasoning quality.
`citation_review_status=no_presence_claims` means the audit made no structured absence
claims, not that all evidence use passed a scientific review. Historical rows have
NULL citation/benchmark fields instead of invented retrospective scores.

New durable tables are `critic_investigations`, `critic_agent_calls`,
`critic_retrievals`, and `critic_audits`. Older Critic reports are preserved. Full exports
live under `round_001/investigations/<investigation_id>/investigation.json`;
`critic_investigation_latest.json` is the small current summary. The prior single-call
`critic_report.json/.md` files are not overwritten by an investigation.
