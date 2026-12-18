# Planner–Critic integration

This combines the Critic work from `feat/crtic` at `8ba6190` with the Planner
integration at `fc943c5`, followed by audit recovery and transport fixes verified
in the [ten-round live pilot](planner-critic-live-pilot.md). The Critic and
Evaluator are optional research features; their scientific judgment is not
validated. Existing experiment databases and source branches are preserved.

The optional loop is:

```text
Seed baseline (once)
  → Planner → Designer workers → screen/predict → select/dock
  → multi-metric evaluation → bounded Critic → independent Evaluator
  → save analysis and elites
  → next Planner receives scorecard, elites and eligible prior Critic notes
```

`planner.use_previous_critic: true` enables the new handoff. It reads the latest
investigation for the immediately previous round's active evaluation. A completed
live-mode investigation, passed execution checks, a completed acceptable audit,
and valid saved citations are required. Missing, invalid, replayed, or flagged
reviews are withheld, with a recorded reason. The Planner can continue from the
numeric scorecard and elite archive when feedback is withheld; the driver is not
a human approval gate.

Notes are bounded to 12,000 characters and carry the source round, investigation
ID, stable molecule IDs, findings, candidate reviews and suggested next steps.
Oversize items are omitted whole and counted. The handoff records report and
notes hashes. No promote/demote list or motif rule is automatically inferred from
free text. The Planner prompt labels these notes as unverified model
interpretations. Audit acceptance does not establish scientific correctness.
The rules-only Planner does not interpret these free-text notes; the LLM Planner
receives them in its prompt.
Next steps and findings take priority over candidate reviews in this bounded
handoff. Explicit, source-bound re-audits can supply the active verdict; older
results remain intact and an unapproved newer audit cannot use a stale accepted
verdict. See [audit recovery](critic-audit-recovery.md).

## Configuration and budgets

`configs/team-planner-critic.example.json` is a two-round live template requiring
local ChemProp and pIC50 model artifacts and the assay snapshot/context paths.
It is not an offline demo. Use a fresh run ID after this merge because component
and prompt identities have changed. Installation must include the new
`strategy_planner` package (`python -m pip install --no-deps -e .` in an existing
environment with dependencies).

The inherited Planner contract requests **10 Designer workers × 5 proposals =
50 proposals per round**, followed by up to **4 candidate dockings**. This differs
from the earlier four-proposal experiment. The starting parent consumes one
docking attempt in round 1 and is reused in round 2: at most 9 unique evaluations
in this two-round configuration. Screening, duplicates or failures may yield
fewer successful results.

`round.docking_budget_scope` defaults to `run`, preserving the Critic branch's
old run-wide limit. Planner examples explicitly opt into `round` scope. Failed
or interrupted docking attempts consume their reserved slot. Scope cannot change
within a saved run. A Planner receives the remaining candidate budget after the
seed baseline, bounded by the configured batch size.

The combined example permits one Planner call, one call per Designer worker, and
up to four Critic/Evaluator calls per round (two retrieval decisions, final report,
audit). That is up to 15 model requests per round and 30 across two rounds.
These are request ceilings, not guarantees of successful results or a global
token/currency budget. Potency remains a research-only annotation.

For the 50-proposal batch, the example allows 400,000 audit input bytes, 12,000
output tokens for each final Critic/Evaluator response, and separate 600-second
Critic/Evaluator timeouts. Its 800,000-token investigation allowance includes
conservative input/output reservations. These are per-investigation limits,
not a total run token budget. Unconfigured timeouts retain the 180-second default.
SDK retries remain disabled; the larger timeout does not resend failed requests.

Planner requests and raw responses are saved under `round_NNN/planning/attempt_*`.
Responses are replayed on restart; requests without responses are never resent.
Schema repairs, when configured, use a separate counted attempt. Hidden Designer
transport retries have been removed; uncertain calls require deliberate recovery.
The Planner also honors the configured credentials file and caps each response
at 6,000 tokens. Its usage is saved under `planning/usage.json` and in plan metadata.

For a deliberately authorized live run after checking local paths:

```bash
python scripts/run_rounds.py \
  --config configs/team-planner-critic.example.json --rounds 2
```

The driver creates a fresh ID by default. Resume with `--run-id <saved_id>` and
the intended `--start-round`. Scientific settings remain fixed under a saved ID.
The one supported manifest extension increases `planner.max_rounds` for a new
round, recording the change separately while preserving earlier configurations.

## Inspecting the handoff

Each round exports `planner_request.json`, `planner_feedback.json`,
`round_spec.json`, `agent_traces.json`, and `round_metrics.json`. SQLite's durable
`stages` record stores the same input and handoff alongside the Planner result.
In TablePlus:

```sql
SELECT round_id,
       json_extract(payload, '$._critic_feedback.status') AS feedback_status,
       json_extract(payload, '$._critic_feedback.source_round_id') AS source_round,
       json_extract(payload, '$._critic_feedback.investigation_id') AS critic_id,
       json_extract(payload, '$._critic_feedback.audit_verdict') AS audit_verdict,
       json_extract(payload, '$.meta.source') AS planner_source,
       json_extract(payload, '$.meta.usage.api_calls') AS planner_requests
FROM stages WHERE name = 'planning' ORDER BY round_id;
```

## Verification scope

See `planner-critic-integration-verification.json` for the original offline results
and `planner-critic-ten-round-extension.json` for the later live experiment.
Tests use scripted model replies and synthetic prediction/docking scores around
the real controller, Planner validation, chemical checks, SQLite, Critic, and
Evaluator orchestration. They cover the two-round driver, the LLM request path,
the feedback gate, budget scopes, baseline reuse, and restart/uncertain-call
handling. The original integration checks made no external model requests or
scientific dockings. The later ten-round run completed 41 dockings, but exposed
Critic timeouts, response-validation failures, and unsupported absence claims.
Across all ten rounds, effective audits were acceptable in four, needed review
in three, and were incomplete in three. No matched control was run. These results
establish execution behavior, not improved biological potency or reliable
scientific judgment by the combined agents.
