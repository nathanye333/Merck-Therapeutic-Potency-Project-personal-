# Linked-evidence Critic scenarios

This diagnostic asks a focused question whose answer needs a real source lookup:
find proposal_0001's closest training neighbor, follow its first assay reference,
and report the original endpoint, measurement, target and substrate. Explain what
the neighbor's measurement establishes about the candidate and propose a next step.

| Controlled case | Initial evidence | Expected retrievals | Expected outcome |
|---|---|---|---|
| Simple | Candidate, policy, neighbors and relevant assay | None | Answer from supplied records |
| Linked | Candidate and policy | Training neighbors → discovered assay reference | Answer using source records |
| Unresolvable | Candidate and policy | Training neighbors → unavailable source record | State the gap; leave source facts null |

All three use the same saved candidate, question and model. These are three
availability conditions of **one example**, not independent molecular experiments.
Case labels and reference answers stay local. Each request is stateless and contains
only its own visible evidence and recorded steps. Assay IDs are hidden from the
catalog until a retrieved neighbor supplies the reference; code rejects guessed IDs.
The unresolvable case deliberately withholds its source record in a separate frozen
packet. It does not change or deny the existence of the real record.

## Source provenance and pipeline use

`critic_assays.py` joins each neighbor's standardized structure and assay ID to
the locally saved ChEMBL activity/assay snapshots. Dataset, split and source hashes
must match the validated potency bundle and curation report. Returned fields are
allowlisted; each source record is hashed. At most 20 matching activity records
are returned per assay, with explicit omission counts. Null fields stay null.
Raw matching records are not assumed to have all survived training curation.

The authored example is training neighbor `ef01d713e549756b721201c7`, assay
`CHEMBL5355125`, activity `25587764`: source IC50 = 55.0 nM, target `CHEMBL204`,
substrate `S-2238`. This is **not an experimental measurement of proposal_0001**.
References are fixed before execution and never included in a model request.

The same `assay_records` tool is available to ordinary investigations when
`evaluation.context.assay_snapshot_dir` and `dataset_dir` are configured. See
`configs/team-potency-linked-context.example.json`. Existing configurations keep
assay snapshots disabled. Context budgets still apply; a discovered reference may
be omitted by that budget, in which case retrieval returns no source record.

## Transport and limits

New investigation requests include a `response_format` JSON schema and retain local
schema/citation validation. Prose followed by JSON remains invalid: there is no
automatic extraction, repair, retry, or fallback to unconstrained generation.
Raw responses and diagnostics are preserved even when validation fails.
See the [vLLM structured-output API](https://docs.vllm.ai/en/latest/features/structured_outputs/)
and [NRP API documentation](https://nrp.ai/documentation/userdocs/ai/llm-managed/api-access/).
Compatibility with the actual selected endpoint must be checked in the live result.

The complete diagnostic is capped at **9 requests and 200,000 tokens**, with at
most two retrieval decisions plus a final answer per case. A simple early stop uses
two requests; the expected three-case path uses eight. Output limits are 1,600
tokens per decision and 2,000 per final answer. Input bytes, schema bytes and an
envelope allowance reserve capacity conservatively; actual usage replaces that
reservation when known. Unknown usage, invalid responses, provider errors or
excess usage stop further dispatch. No additional Evaluator requests are sent.

## Run and review

```sh
.venv/bin/python -m workflow_controller.critic_scenarios prepare --directory runs/critic_linked_scenarios
.venv/bin/python -m workflow_controller.critic_scenarios run --directory runs/critic_linked_scenarios
.venv/bin/python -m workflow_controller.critic_scenarios export --directory runs/critic_linked_scenarios
```

Prepare/export are offline. Run sends the frozen, authorized packets to NRP.
All new state is separate from the prior pilot and molecular runs. Their logical
database hashes are checked before dispatch and at export. Restarting reuses saved
responses and never resends an uncertain request. Changed implementation or protocol
requires a fresh directory; previous results must not be overwritten or relabeled.

In TablePlus, open `runs/critic_linked_scenarios/state.sqlite`:

| View/table | Use |
|---|---|
| `scenario_results` | Outcome, exact-answer check, retrieval count, source measurement, limitations, next step, requests, tokens and runtime |
| `scenario_checks` | Each exact reference comparison and retrieval-path check |
| `critic_steps` | Ordered questions, tool calls, evidence IDs and diagnostics |
| `critic_agent_calls` | Exact requests, raw responses and usage |
| `agent_token_usage` | Recorded token use and available context ratios |

`completed` means execution finished. `reference_check=passed` means the structured
facts, required citations and expected retrieval path match the authored reference.
Neither establishes that all prose is supported, that recommendations are useful,
or that multi-hop generally improves scientific reasoning. Human review stays
pending. The next stronger experiment would use several independently authored
cases and compare against one-pass answers given the same final evidence.

## Recorded live diagnostic — October 13, 2026

The approved run completed with eight requests, 24,664 reported tokens, no unknown
usage and no retries. The returned model was `Qwen/Qwen3.8-27B`. All eight
schema-bearing requests returned raw JSON accepted by local validation. A cached
restart added zero requests. The previous pilot and both molecular databases
retained their logical hashes.

| Case | Retrievals | Reference checks | Tokens |
|---|---:|---|---:|
| Simple | 0 | Passed | 8,203 |
| Linked | 2: neighbors → assay | Passed | 8,632 |
| Unresolvable | 2: neighbors → unavailable record | Passed | 7,829 |

All 27 predefined structured checks passed. The available-source cases correctly
returned the neighbor's IC50 of 55.0 nM and S-2238 substrate; the withheld-source
case returned null for the requested source fields and `insufficient_evidence`.
All three kept `candidate_activity_established=false`.

Assistant inspection found an issue outside those checks: the withheld-source
answer says the gap prevents establishing any specific activity for the neighbor,
although a curated neighbor activity summary remains visible. The narrower claim
is that the raw assay details cannot be verified from that packet. Suggestions to
obtain a high-confidence prediction also need prerequisites and explicit treatment
of the candidate's low similarity. These are preserved as review concerns, not
silently edited responses or human ratings. Independent human review remains pending.

See `docs/critic-scenarios-verification.json` for execution evidence and inspection
notes. This demonstrates the expected lookup and stopping behavior on one controlled
example; it does not establish general scientific reasoning quality or superiority.
