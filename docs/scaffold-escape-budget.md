# Scaffold-escape budget

Dedicated chemotype-hop budget for F2 QED-pen campaigns.

## Auto (Phase A)

Active when `escape_budget_enabled` and either:

- `n_lineages_le_soft < escape_min_lineages` (default 3), or
- run-best `>` `soft_threshold + escape_phase_a_margin` (default 0.8)

Overrides selection `mode_allocation` to `escape_mode_allocation` (default 50/50 local/explore), keeps an explore quality gate (`escape_mode_quality_top_fraction`, default explore 0.5), and keeps ≥ `escape_min_explore_slots` explore seats. On QED-pen runs, selection also hard-rejects `hard_ban_smarts` (default sulfonamide + adamantane) and may raise `anti_grease_qed_floor` to `escape_anti_grease_qed_floor` while escape is active.

## Meta force (`decision=escape`)

Meta may emit at any phase:

```json
{
  "decision": "escape",
  "auto_patch": { "planner": { "force_escape_rounds": 5 } },
  "wave": { "recipe": "qed_pen_scaffold_escape", "dock_budget": 48, "parents": ["..."] }
}
```

Optional offline `qed_pen_scaffold_escape` wave runs first; then the live trial restarts with `force_escape_rounds`. Mid-run: write `campaign_inbox.json` with `force_escape_rounds` / `force_escape_budget`.

## Ablation (manual)

1. Point seeds at a pre-MolOpt-like elite set (or strip the FDJQSQUQ series).
2. Run short meta (~15–20 rounds) and/or issue `decision=escape` once.
3. Check `selection_report.json` for `escape_budget_active` / `escape_reason` (`phase_a` | `meta_force` | `inbox_force`) and that explore seats were docked.
4. Success signal: ≥1 new Murcko beating the −10.59 island by ≥0.3 f, or confirmed escape seats under `meta_force`.
