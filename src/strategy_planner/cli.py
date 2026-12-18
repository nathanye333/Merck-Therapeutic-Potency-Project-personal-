"""CLI for running the Strategy Planner on a PlannerRequest JSON."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from strategy_planner.planner import (
    DEFAULT_ENABLE_THINKING,
    DEFAULT_MODEL,
    DEFAULT_REASONING_EFFORT,
    run_planner,
)
from strategy_planner.schemas import PlannerRequest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Plan the next round (RoundSpec + worker packets; no SMILES batches)."
    )
    parser.add_argument(
        "--state",
        "--request",
        dest="request_path",
        type=Path,
        required=True,
        help="Path to a PlannerRequest JSON file.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Path to write PlannerResponse JSON.",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument(
        "--reasoning-effort",
        default=DEFAULT_REASONING_EFFORT,
        choices=("low", "medium", "xhigh"),
    )
    parser.set_defaults(enable_thinking=DEFAULT_ENABLE_THINKING)
    think = parser.add_mutually_exclusive_group()
    think.add_argument(
        "--enable-thinking",
        dest="enable_thinking",
        action="store_true",
        help="Enable model thinking/reasoning (default: off).",
    )
    think.add_argument(
        "--no-reasoning",
        dest="enable_thinking",
        action="store_false",
        help="Disable model thinking/reasoning.",
    )
    parser.add_argument(
        "--rules-only",
        action="store_true",
        help="Skip the LLM and emit the deterministic rules plan.",
    )
    args = parser.parse_args(argv)

    payload = json.loads(args.request_path.read_text(encoding="utf-8"))
    request = PlannerRequest.model_validate(payload)

    try:
        response = run_planner(
            request,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            enable_thinking=args.enable_thinking,
            use_llm=not args.rules_only,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(response.model_dump(mode="json"), indent=2),
        encoding="utf-8",
    )
    if response.stop:
        print(f"Wrote stop plan to {args.out}: {response.stop_reason}")
    else:
        print(f"Wrote {len(response.workers)} workers to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
