"""CLI for running the Molecular Designer on one seed request JSON."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from molecular_designer.designer import (
    DEFAULT_MODEL,
    DEFAULT_REASONING_EFFORT,
    DesignerGenerationError,
    run_designer_for_seed,
)
from molecular_designer.schemas import DesignerRequest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Propose a batch of SMILES for one Designer seed (no ChemProp/dock)."
    )
    parser.add_argument(
        "--seeds",
        "--request",
        dest="request_path",
        type=Path,
        required=True,
        help="Path to a DesignerRequest JSON file (single seed).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Path to write DesignerResponse JSON.",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"NRP chat model ID (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--reasoning-effort",
        default=DEFAULT_REASONING_EFFORT,
        choices=("low", "medium", "xhigh"),
        help=f"qwen3 reasoning effort when thinking is on (default: {DEFAULT_REASONING_EFFORT})",
    )
    parser.add_argument(
        "--no-reasoning",
        action="store_true",
        help="Disable model thinking/reasoning (sets enable_thinking=False).",
    )
    args = parser.parse_args(argv)

    payload = json.loads(args.request_path.read_text(encoding="utf-8"))
    request = DesignerRequest.model_validate(payload)

    try:
        response = run_designer_for_seed(
            request,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            enable_thinking=not args.no_reasoning,
        )
    except DesignerGenerationError as exc:
        print(f"Designer failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(response.model_dump(), indent=2),
        encoding="utf-8",
    )
    print(f"Wrote {len(response.candidates)} candidates to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
