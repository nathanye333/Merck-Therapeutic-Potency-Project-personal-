# Audit capacity and explicit recovery

The 50-proposal live pilot exposed three audit execution problems: a 200 KB
input cap, a 180-second response timeout, and a response contract allowing only
30 recommendation reviews despite requiring 45. A returned audit also used an
informational `coverage` finding without the required structured citation claim.

The shared `team-planner-critic.example.json` uses a 400,000-byte audit cap,
separate 600-second Critic and Evaluator timeouts, and 12,000 output tokens for
each final response. `critic_timeout_seconds` and `audit_timeout_seconds` are
independent investigation settings, each defaulting to 180 seconds and accepting
integer values from 30 to 1,800. SDK automatic retries remain off. These settings
allow future requests more time; they do not retry historical failures.

Audit rubric 6 supports the Critic's full candidate/action capacity and requires
at least one citation claim in the schema for every `coverage` finding, including
informational findings. Historical rubric 5 records retain their original
contract. Exact recommendation coverage and semantic/policy checks still run
after parsing; format validity does not establish scientific correctness.

`critic_audit_wire` replaces repeated values with explicit JSON-pointer
references and uses compact serialization. Every packet must reconstruct exactly
to the canonical payload. The reference index distinguishes generated references
from literal reference-like data. Original evidence, IDs, visibility, reports,
prompts, traces, and inventories remain available. No evidence is truncated.

`critic_reaudit` records a deliberately named new attempt when the user requests
one. It preserves old audits and calls, including timeouts with unknown usage.
Unknown usage retains its entire reservation against the investigation budget.
Repeated execution of the same named attempt cannot resend a failed or uncertain
request. Source hashes bind the audit to the exact saved Critic report and
evidence. The latest matching re-audit supplies Planner feedback only when its
status is completed and its verdict is acceptable; an incomplete newer attempt
cannot fall back to a previously accepted one.

Local inspection views are `critic_reaudit_results` and
`critic_reaudit_findings`. Full plans and raw responses are retained in
`critic_reaudits` and `critic_reaudit_calls`, with exports under each round's
`reaudits` directory. The original timeout remains in `critic_agent_calls`.

Offline checks include a 50-candidate audit, lossless transport and tampering
rejection, immutable prior scientific/audit records, source-bound feedback,
unknown-usage accounting, SDK timeout settings, and restart behavior.

The five-round extension uses rubric 7 after round 2 confused the Evaluator's own
two warnings with the Critic's six source findings. Each new request carries a
code-generated `finding_review_targets` worklist with source indices, report
references, and exact source findings. The outgoing schema specifies the exact
review count and one occurrence of every source index. Runtime validation still
rejects missing, duplicated, or unknown indices and a changed worklist; it never
fills in missing judgments or changes a verdict to pass. The prompt distinguishes
source findings from audit warnings and asks the Evaluator to reconcile withdrawn
warnings with its final summary. These constraints address coverage and identity,
not whether the review's scientific interpretation is correct.

The recorded six-source/two-review failure is retained as an offline regression.
Historical rubric 6 responses remain valid under their original contract. The
five-round configuration and project context are separate local files; completed
round configurations and failed responses are preserved.

The first worklist audit reviewed all six source findings but treated MAE
1.3357680662643243, correctly quoted as 1.34, as a different metric. Its
`needs_review` verdict is preserved. The prompt now explicitly accepts ordinary
rounding at the stated precision and requires metric identity to follow source
fields, population, and units rather than resemblance to another rounded value.
This does not automatically overturn existing warnings or establish review quality.

Increasing `planner.max_rounds` is supported for a new round while all other run
manifest fields remain unchanged. `run_round_limit_extensions` records the
previous manifest, new manifest, and first affected round. `run.manifest` and
existing round configurations remain intact. Requests to decrease the limit,
change scientific settings, change another Planner option, or rewrite an existing
round still fail. Loading an old round uses the manifest effective for that round.
