#!/usr/bin/env python3
"""Build data/f2_cluster_basins.jsonl (best F2 per Dockstring cluster).

Usage (from repo root)::

    python scripts/build_f2_cluster_basins.py

Regenerate when dockstring-dataset.tsv or cluster_split.tsv changes.
The ``data/`` directory is gitignored; run this once before cluster-basin reseed.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset",
        type=Path,
        default=ROOT / "data" / "dockstring-dataset.tsv",
    )
    parser.add_argument(
        "--clusters",
        type=Path,
        default=ROOT / "data" / "cluster_split.tsv",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=ROOT / "data" / "f2_cluster_basins.jsonl",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Default: alongside --out as *.manifest.json",
    )
    parser.add_argument("--pool-fraction", type=float, default=0.10)
    parser.add_argument("--target", default="F2")
    args = parser.parse_args(argv)

    from docking_selection.basin_index import build_f2_cluster_basins

    basins = build_f2_cluster_basins(
        dataset_path=args.dataset,
        cluster_split_path=args.clusters,
        out_jsonl=args.out,
        out_manifest=args.manifest,
        pool_fraction=args.pool_fraction,
        target=args.target,
    )
    print(f"Wrote {len(basins)} basins → {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
