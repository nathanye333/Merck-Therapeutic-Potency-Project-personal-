# Live Planner–Critic pilot, 13 October 2026

**Latest result: ten rounds completed, with all 41 docking attempts successful.**
The run evaluated 40 candidates and one parent baseline, docked once and reused.
Generation accepted 388 proposals; 108 duplicate exclusions left 280 eligible
unique candidates. The database contains 281 structures including the parent.

| Round | Eligible | Best docking | QED of best candidate(s) | SA of best candidate(s) | Effective audit |
|---|---:|---:|---:|---:|---|
| 1 | 41 | -8.8 | 0.781 | 1.937 | acceptable after re-audit |
| 2 | 46 | -9.4 | 0.513–0.746 | 1.994–2.049 | needs_review |
| 3 | 28 | -9.6 | 0.576 | 2.285 | acceptable |
| 4 | 35 | -10.4 | 0.305 | 2.308 | needs_review |
| 5 | 37 | -10.9 | 0.289 | 2.427 | acceptable |
| 6 | 13 | -10.7 | 0.311 | 2.209 | incomplete |
| 7 | 28 | -10.9 | 0.269 | 2.544 | incomplete |
| 8 | 21 | -11.0 | 0.294 | 2.295 | incomplete |
| 9 | 13 | -10.0 | 0.262 | 2.438 | acceptable |
| 10 | 18 | -10.5 | 0.311 | 2.240 | needs_review |

The parent docking score is -7.7, QED 0.775, and SA 1.715. The best score is
Round 8 Candidate 6 (`mol_46fd814c75bda4642f27ab01`), at -11.0 with QED 0.294
and SA 2.295. Its predicted pIC50 is 5.247, with `low_similarity` applicability.
All 40 docked candidates have low-similarity potency applicability. No candidate
experimental potency was measured. The five added rounds improved the numerical
best by only 0.1 versus Round 5 (-10.9). This suggests diminishing returns in this
trajectory, not statistical evidence of convergence or improved biological potency.
QED remains much lower and SA higher than the parent; these metrics remain separate.

The Planner used six local, three diverse, and one exploratory worker in rounds
6–7. After the plateau, Round 8 switched to three local, three diverse, and four
exploratory workers. Rounds 9–10 returned to six/three/one after the numerical
improvement. These observed adaptations do not establish causal benefit from the
Critic: no matched control was run. The horizon was extended from 3 to 5 to 10,
and earlier rounds retain their original configurations.

The computational loop finished, but the Critic is not consistently reliable.
Round 6 and Round 8 final Critic calls timed out at the 180-second client limit.
Neither was retried; both preserve unknown provider usage and incomplete audits.
Round 7 used the `investigate` action for 24 undocked candidates, violating the
current promotion policy. Its final report failed validation, and the Evaluator
then referenced an unavailable report passage. These failures are preserved.
Round 9 passed its audit. Round 10 returned `needs_review`: its Critic claimed
no experimental activity was available for candidates or their nearest training
neighbors, while neighbor measurements existed in the frozen packet but were
not retrieved or visible to the final Critic. Missing linked raw assay records
did not justify that broad absence claim. See the individual timeout, validation,
and evidence review JSON files in the run directory.

Unapproved feedback was withheld throughout: Round 6 received approved Round 5
feedback; rounds 7–9 received none from their immediate predecessors; Round 10
received approved Round 9 feedback. All five added rounds made one training-neighbor
retrieval followed by a finalize decision. Rounds 6–8 and 10 retrieved only the
training metadata item; Round 9 also received one neighbor evidence item. This
does not demonstrate a deeper multi-hop evidence chain. Context-priority omissions
and missing Designer worker context remain. No audit verdict was overridden.

After two Critic timeouts, the new configurable `critic_timeout_seconds` retained
a default of 180 seconds and was set to 600 for future rounds 9–10. Evaluator timeout
remained 600 seconds. SDK retries remain zero. Molecular settings, selection,
per-call output limits, and total request/docking ceilings were unchanged.
The transport change passed 54 focused tests; log:
`/tmp/merck-ten-round-timeout-tests.log`. The earlier full-suite result remains
1,148 passed, two skipped, seven deselected, and six subtests passed; that was
before this small transport change, not a fresh full-suite result.

Total usage: **151 model requests**, **1,929,195 known provider tokens**, plus
unknown usage from three timed-out requests (one historical, two in this extension).
The unknown requests retain a total conservative token reservation of 475,867;
that is not measured token consumption. The added rounds used 73 requests,
677,201 known tokens, two unknown-usage requests, and 20 successful dockings.
The 153-request and 41-docking ceilings were respected. Requests used the existing
NRP endpoint `https://ellm.nrp-nautilus.io/v1`; the advance Savio authorization
remains recorded, and no endpoint switch occurred. No GitHub push occurred during the experiment.

Database integrity passed. All 110 Planner/Designer response JSON files were
readable, and all 82 docking pose/log files existed and were nonempty. Hashes
confirm the original run manifest and rounds 1–5 scientific records are unchanged.
The round-limit extension is recorded separately. The consolidated
`multi_round_report.json` was rebuilt from all ten saved round reports, and the
five-round report and database backups were preserved.

In TablePlus, refresh `loop_round_comparison`, `loop_docked_molecules`, and
`loop_latest_review_results`. The live database is
`runs/planner_critic_pilot_20261013_182405/state.sqlite`; the completed backup is
`state.completed_ten_rounds.sqlite` in the same directory. The portable verification summary is
`docs/planner-critic-ten-round-extension.json`; full records are preserved locally
in `ten_round_extension_results.json`.

## Historical five-round result

**Latest result: five rounds completed.** All 21 docking attempts succeeded:
20 candidates plus one parent baseline, reused in later rounds. Generation
returned 228 accepted proposals; removing 41 duplicates left 187 eligible unique
candidates. The database contains those 187 structures plus the parent.

| Round | Eligible | Duplicates | Best docking | QED of best-docking candidate(s) | SA of best-docking candidate(s) | Effective audit |
|---|---:|---:|---:|---:|---:|---|
| 1 | 41 | 1 | -8.8 | 0.781 | 1.937 | Acceptable after explicit re-audit |
| 2 | 46 | 2 | -9.4 | 0.513–0.746 | 1.994–2.049 | Needs review |
| 3 | 28 | 21 | -9.6 | 0.576 | 2.285 | Acceptable |
| 4 | 35 | 7 | -10.4 | 0.305 | 2.308 | Needs review |
| 5 | 37 | 10 | -10.9 | 0.289 | 2.427 | Acceptable |

Round 2 has two tied best docking scores; the ranges preserve their different
QED/SA trade-offs. The parent docking score is -7.7, QED 0.775, and SA 1.715.
Round 5 Candidate 10 reached -10.9, a numerical improvement of 3.2 versus the
parent. Its QED is lower and SA higher than earlier best-scoring candidates.
This is improvement in a docking objective, not evidence of improved measured
potency or overall drug quality. All docked candidates remain in the potency
model's `low_similarity` domain.

The user authorized continuing with scores and saved results when Critic feedback
was unapproved. Round 3 withheld Round 2 feedback; Round 4 received approved
Round 3 feedback; Round 5 withheld Round 4 feedback. Round 2 had received approved
Round 1 feedback. The unapproved audit verdicts were never changed locally.
No matched control was run, so this experiment does not establish a causal
benefit from Critic feedback.

The new rounds each used one training-neighbor retrieval followed by a finalize
decision, not a demonstrated chain of two useful evidence retrievals. Round 4's
Critic inferred absent neighbor activity from missing raw linked assay records.
Neighbor summaries existed in the frozen evidence, but none were visible to its
final request; the Evaluator also overstated their visibility. Both issues are
documented in `round_004_visibility_review.json` and the original responses remain
unchanged. Context-priority omissions and missing Designer worker context remain.
Acceptable automated audits are not independent scientific validation.

The final total is 78 model requests and 1,251,994 known provider tokens, plus
unknown usage from the historical timed-out audit. The three added rounds used
45 model requests, 604,794 known tokens, and 12 dockings. There were no new
unknown-usage calls. Requests used the existing NRP endpoint
`https://ellm.nrp-nautilus.io/v1`; the user's advance Savio authorization is
recorded, and no endpoint switch was performed. No GitHub push occurred during the experiment.

All 55 Planner/Designer responses, all five round summaries, and all 42 docking
pose/log files were checked. Database integrity passed. Round 1–2 scientific
records and the original run manifest have matching before/after hashes. The
round-limit change is recorded separately in `run_round_limit_extensions`.
The implementation's prior offline verification passed 1,148 tests, with two
skipped, seven deselected, and six subtests passed.

In TablePlus, use `loop_round_comparison`, `loop_docked_molecules`, and
`loop_latest_review_results`. The latter includes the effective re-audits and
the final dated experiment review. The database remains
`runs/planner_critic_pilot_20261013_182405/state.sqlite`; a completed backup is
`state.completed_five_rounds.sqlite` in that directory. Full verification is in
`docs/planner-critic-five-round-extension.json` and the run's
`five_round_extension_results.json`.

## Historical extension setup

Before the user authorized continuation, a five-round configuration was ready and the new
round-limit extension mechanism preserves original manifests. Two additional
Round 2 audits now cover all six source findings. Both returned `needs_review`
because the Evaluator incorrectly infers metric confusion from a correctly
rounded MAE (1.335768... to 1.34), even after a general precision clarification.
These verdicts remain unchanged. Rounds 3–5 have not started. The requested choice
is whether to continue using scorecards while withholding unapproved Critic
feedback, or retain the strict audit stop gate and improve the Evaluator first.

There are now 33 total model requests, 647,200 known tokens plus one historical
unknown-usage request, and nine completed docking attempts. All 1,148 offline
tests passed, with two skipped, seven deselected, and six subtests passed. The
extension ceiling is 78 model requests and 21 docking attempts including prior
work. `loop_latest_review_results` is the current dated DB review snapshot;
`docs/planner-critic-five-round-extension.json` contains the detailed verification.
No GitHub push occurred.

## Previous recovery run

After the authorized fix and rerun, the audit capacity and
timeout fixes recovered round 1, whose new audit was accepted. Its feedback
reached the round 2 Planner. Round 2 generated 46 eligible molecules and completed
four new dockings, but its Evaluator response failed exact finding coverage.
The pilot stopped before round 3, with feedback withheld. The conditional control
did not start. No GitHub push occurred.

| Stage | Best docking score | Audit / continuation |
|---|---:|---|
| Parent baseline | -7.7 | Reused in round 2 |
| Round 1 | -8.8 | Explicit new audit accepted; feedback delivered |
| Round 2 | -9.4 | Invalid audit response; feedback withheld |

There have been **31 of 45 permitted model requests** and **9 of 13 permitted
docking attempts**, all nine dockings successful. Known provider usage is
**452,976 tokens**, plus unknown usage from the historical timed-out audit.
The complete offline suite passed: 1,136 tests, 2 skipped, 7 deselected, and
6 subtests passed. Database integrity checks passed.

### Fixes exercised

The local configuration uses a 400,000-byte audit limit, a 600-second audit
timeout, and 12,000 output tokens. Lossless reference packing reduces repeated
evidence without discarding it. Rubric 6 permits enough recommendation reviews
for the supported candidate batch and requires checkable citation claims for
coverage warnings. Named re-audits preserve original calls, unknown usage and
raw failures; they do not automatically retry uncertain requests.

The first new round 1 audit returned in 86 seconds but had an invalid empty
coverage claim. The strengthened schema was tested before a second new audit,
which completed in 84 seconds and passed validation. The Planner handoff now
retains next steps and findings before candidate details: round 2 received all
three next steps and five findings, plus 21 candidate reviews; 21 further
candidate reviews were explicitly omitted by the handoff size limit.

### Round 2 results and stopping decision

| Molecule | Docking score | Improvement vs parent | Predicted pIC50 | QED | SA |
|---|---:|---:|---:|---:|---:|
| Candidate 5 | -9.4 | +1.7 | 7.323 | 0.746 | 2.049 |
| Candidate 21 | -9.4 | +1.7 | 5.890 | 0.513 | 1.994 |
| Candidate 18 | -9.0 | +1.3 | 5.191 | 0.572 | 2.052 |
| Candidate 11 | -8.7 | +1.0 | 6.147 | 0.539 | 2.122 |

The parent is unchanged. All these potency predictions have `low_similarity`
applicability. Lower docking scores are computational improvements, not evidence
of measured potency. Candidates 5 and 21 are on the declared numerical Pareto
front; the other two are dominated.

The Critic attempted two retrieval hops: training neighbors returned two new
evidence items; following a linked assay returned unavailable and no new evidence
because the frozen context omitted raw records. Thus this run does not establish
successful multi-hop evidence gathering. The worker-context discovery gap and
context-priority problems described below remain unresolved.

The Evaluator returned in 93.71 seconds with 52 recommendation reviews, but only
two of the six required finding reviews. Their explanations describe source
findings 1 and 5, while their indices are 0 and 1. Code rejected the response with
`finding_coverage_mismatch`. The raw, unvalidated verdict is `needs_review`;
the authoritative saved audit is `incomplete / invalid_response`. A warning
also says its claim is supported and that the warning should be removed, but
remains in the returned list. This inconsistency is preserved, not rewritten into
an acceptable verdict. No further live audit was requested merely to obtain a
passing result.

The next substantive work is to make source-finding identities explicit in the
Evaluator contract, verify one review per source finding, and address the
omitted assay/worker context. The live evidence here supports successful
round-to-round feedback delivery, not reliable Evaluator judgment or a causal
claim that Critic feedback improved molecular quality.

### Current database inspection

Use `loop_docked_molecules` for completed molecule results and
`loop_recovery_results` for the dated review snapshot with effective audit
statuses, request counts, and known tokens. The latter includes explicit re-audits;
the older `loop_round_results` still joins the original audit records.
`critic_reaudit_results`, `critic_reaudit_findings`, `critic_steps`, and
`experiment_review` retain the detailed evidence. The latest review is named
`audit_recovery_20261013`.

The database remains `runs/planner_critic_pilot_20261013_182405/state.sqlite`.
Machine-readable verification is in
`docs/planner-critic-recovery-verification.json` and beside the database as
`audit_recovery_verification.json`. Previous verification files remain historical
records.

## Historical record: initial resume

After the initial authorized resume, the 309,853-byte audit passed the
new 400,000-byte cap and was dispatched once. Reading its response timed out
after 180.55 seconds (`APITimeoutError` / `httpcore.ReadTimeout`). No response or
token usage was received. The audit remains incomplete and feedback is withheld;
rounds 2–3 and the control have not started. There have now been **14 pilot
requests**, with **66,260 known tokens plus unknown usage for the timed-out
request**. All five docking results are unchanged. Details are in
`docs/planner-critic-audit-resume-verification.json` and the database's
`experiment_review` row named `audit_resume`. The original size-blocked record is
preserved in `critic_audit_resumptions` and the pre-resume database backup.

The sections below describe the original round and its first stopping condition.

The first real round completed generation, scoring and all five dockings. The
pilot stopped before round 2 because the independent Evaluator's request exceeded
the configured input-size limit. Its audit was never dispatched. The feedback
gate correctly withheld the unaudited Critic report. The conditional control
experiment did not start.

Run: `planner_critic_pilot_20261013_182405` on local
`codex/planner-critic-integration`, source commit `5a7d778`. No GitHub push.

## Results

Ten Designer requests asked for 50 proposals. Chemistry validation accepted 42;
one cross-worker duplicate left 41 unique eligible molecules, all successfully
scored. Four were selected, and all four plus the starting parent docked
successfully using the same DOCKSTRING settings.

| Molecule | Docking score | Improvement vs parent | Predicted pIC50 | QED | SA |
|---|---:|---:|---:|---:|---:|
| Starting parent | -7.7 | — | 5.984 | 0.775 | 1.715 |
| Candidate 7 | -8.8 | +1.1 | 6.799 | 0.781 | 1.937 |
| Candidate 25 | -8.5 | +0.8 | 5.271 | 0.622 | 2.047 |
| Candidate 26 | -8.4 | +0.7 | 5.918 | 0.516 | 2.081 |
| Candidate 8 | -8.2 | +0.5 | 4.614 | 0.815 | 1.904 |

Positive docking improvement means the candidate's docking score is lower than
the parent's. These are computational comparisons, not experimental potency
results. All five pIC50 predictions have `low_similarity` applicability. Candidates
7 and 8 are on the candidate Pareto front; 25 and 26 are dominated on the declared
docking/QED/SA axes. QED is maximized and SA minimized under this numerical policy.

## Execution and cost

| Component | Requests | Provider-reported tokens |
|---|---:|---:|
| Planner | 1 | 3,180 |
| Designers | 10 | 12,790 |
| Critic | 2 | 50,290 |
| Evaluator | 0 | 0 |
| **Total** | **13** | **66,260** |

All dispatched requests have recorded token usage and saved responses. The
returned model was `Qwen/Qwen3.8-27B` through the configured `qwen3-small` alias.
The Critic used one training-neighbor retrieval, then produced a schema-valid
report covering all 42 candidate rows. Its structured execution checks passed.
It did not receive an independent completed audit. Schema/citation checks alone
do not establish the correctness of its prose.

## Why continuation stopped

1. **Audit packet too large.** Reconstructing the exact request offline gave
   **309,853 input bytes**, versus the **200,000-byte** audit limit. The main
   components were available evidence (143,279 bytes), trace (33,896),
   recommendation inventory (32,687), citation inventory (27,772), and final
   report (15,622), plus schemas, prompts and serialization overhead. The
   Evaluator was blocked locally before any request; this is not a provider
   context-window error.
2. **Useful context was crowded out.** The 100,000-character context collector
   omitted 61 evidence records, including the project brief, all five pose
   summaries and all 47 linked raw assay records considered. It fills the
   packet in insertion order, allowing broad Designer/neighbor context to consume
   room before these sources. The Critic could retrieve a neighbor summary but
   no linked raw assay record was available in its frozen evidence snapshot.
3. **A Planner integration gap hid worker instructions.** The collector searches
   `generation/seed_*/designer_request.json`; this run writes ten
   `generation/worker_*/designer_request.json` files. None of those full requests
   entered Critic context, although candidate hypotheses were present separately.
4. **Conservative reservation limited retrieval.** The Critic stopped after one
   retrieval with `token_budget`, retaining reserved capacity for its final
   report and audit. Its configured 400,000-token reservation budget is distinct
   from actual provider usage. This round cannot demonstrate successful multi-hop
   investigation or Critic-informed planning across rounds.

The final Critic also repeated numeric metric values despite the prompt asking
it to leave numbers in the code-generated scorecard. This is an observed prompt
compliance issue; the incomplete audit must not be presented as an endorsement.

## Next implementation work

Support the Planner worker request layout, prioritize core project and selected
molecule context, and retrieve linked records on demand. Bound the audit packet
by removing duplicated representations while preserving evidence, provenance,
citation checks and explicit omissions. Add an offline regression using a
realistic 50-proposal batch before another live loop. Preserve this failed
scaling case; do not overwrite its audit or relabel it as passing.

## Local inspection

Database: `runs/planner_critic_pilot_20261013_182405/state.sqlite`.

- `loop_docked_molecules`: parent and four candidate results.
- `loop_round_results`: round status, feedback status and model usage.
- `experiment_review`: saved stop decision and diagnosis.
- `critic_runs`, `critic_steps`, `agent_token_usage`: request and retrieval trace.
- `critic_audits`: the explicit `incomplete / input_size_limit` record.

Machine-readable results are in
`docs/planner-critic-live-pilot-verification.json`. Exact local diagnosis and
configuration are stored beside the database. The control directory contains
only preparation/status records; no control requests or dockings occurred.

## Temporary local limit increase

At the user's request, separate prospective configs now use a 400,000-byte
audit cap: `configs/planner-critic-pilot-audit400k.local.json` and
`configs/planner-critic-control-audit400k.local.json`. Their run IDs end in
`_audit400k`; the original frozen configs and completed run remain unchanged.

The associated investigation reservation cap is 800,000 tokens. The recorder
conservatively reserves one token per input byte plus an envelope allowance;
the worst-case allowance for two hops, a final report and an audit is 736,384.
This is a maximum reservation, not expected or measured usage. Request counts,
output limits, docking budgets, and the requirement for an approved audit remain
unchanged.

Offline reconstruction of the saved 309,853-byte audit request passes all
dispatch gates with the new settings, with 90,147 bytes of audit headroom.
Verification is saved in `runs/planner_critic_audit_limit_400k/preflight.json`.
No additional external requests were sent. These settings address only the
size block; omitted context and worker-folder discovery are still unresolved.

## Resuming a locally blocked audit

`workflow_controller.critic_audit_resume` reuses a completed Critic report whose
audit was blocked before dispatch by `input_size_limit` or `token_budget`.
It checks the original implementation and execution trace, permits increased
audit capacity with the same model, and sends at most one Evaluator request.
Generation, scientific scores, docking, and Critic requests are reused.

The original blocked audit and both configurations are retained in
`critic_audit_resumptions`; the new result appears in the existing audit views.
Repeated execution reuses the recorded response. Failed or uncertain dispatched
requests cannot be retried through this path. The existing Planner feedback
gate still requires an acceptable completed audit.

For this pilot, `configs/planner-critic-pilot-resume.local.json` targets the
original run ID, raises audit input to 400,000 bytes and the investigation
reservation to 800,000 tokens, and allows 12,000 output tokens for the structured
reviews of 42 candidate actions plus findings and next steps.
The pre-resume database backup is `state.before_audit_resume.sqlite` beside the
active database. The exact preview, plan, and result are saved in the round's
`audit_resumptions` directory.
