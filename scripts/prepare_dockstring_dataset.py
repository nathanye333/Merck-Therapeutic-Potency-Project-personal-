#!/usr/bin/env python3
"""Atomically stage and validate the full DOCKSTRING dataset.

With ``--source`` the file is copied from an existing local/shared location.
Without it, the official URL exposed by the installed DOCKSTRING package is
downloaded explicitly through :func:`download_dataset`.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import urllib.request

from docking_selection.dockstring_data import (
    DatasetUnavailable,
    DockstringDataset,
    download_dataset,
)


DEFAULT_MIN_ROWS = 250_000
# Official DOCKSTRING Figshare article 16511577, file cluster_split.tsv.
CLUSTER_SPLIT_URL = "https://ndownloader.figshare.com/files/35948123"


def prepare_clusters(directory: Path, dataset_report: dict, *, source: Path | None,
                     min_rows: int, force: bool) -> dict[str, object]:
    """Stage the public split and build the branch's existing F2 basin index."""
    from docking_selection.basin_index import build_f2_cluster_basins, file_sha256

    output = directory / "cluster_split.tsv"

    def inspect(path):
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            if not {"inchikey", "smiles", "cluster"}.issubset(reader.fieldnames or []):
                raise ValueError(f"invalid DOCKSTRING cluster split header: {path}")
            count = 0
            for row in reader:
                if not row.get("inchikey") or not row.get("smiles"):
                    raise ValueError(f"invalid cluster split row: {path}")
                int(row["cluster"])
                count += 1
        if count < min_rows:
            raise ValueError(f"cluster split has only {count:,} rows; expected {min_rows:,}: {path}")
        return count

    basin_path = directory / "f2_cluster_basins.jsonl"
    manifest_path = directory / "f2_cluster_basins.manifest.json"
    with tempfile.TemporaryDirectory(dir=directory, prefix=".clusters-") as temporary:
        staging = Path(temporary)
        reuse_split = output.exists() and not force
        candidate = output if reuse_split else staging / output.name
        if not reuse_split:
            if source is not None:
                shutil.copyfile(source.expanduser().resolve(), candidate)
            else:
                with urllib.request.urlopen(CLUSTER_SPLIT_URL, timeout=120) as response, candidate.open("wb") as handle:
                    shutil.copyfileobj(response, handle)
        rows = inspect(candidate)
        cluster_hash = file_sha256(candidate)
        rebuild = not basin_path.exists() or force
        if not rebuild:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if (manifest.get("dataset_sha256") != dataset_report["sha256"]
                    or manifest.get("cluster_split_sha256") != cluster_hash
                    or manifest.get("target") != dataset_report["target"]):
                raise ValueError("existing basin index inputs differ; inspect artifacts and rerun with --force")
            entries = [json.loads(line) for line in basin_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            n_basins = len(entries)
            if n_basins != manifest.get("n_basins") or any(
                not isinstance(row, dict) or not row.get("inchikey") or not row.get("smiles")
                or type(row.get("cluster")) is not int
                or not isinstance(row.get("f2_score"), (int, float))
                or not math.isfinite(row["f2_score"]) for row in entries
            ):
                raise ValueError("existing basin index is incomplete or corrupt; inspect it and rerun with --force")
        else:
            n_basins = len(build_f2_cluster_basins(
                dataset_path=Path(dataset_report["path"]), cluster_split_path=candidate,
                out_jsonl=staging / basin_path.name, out_manifest=staging / manifest_path.name,
                target=dataset_report["target"],
            ))
        if not n_basins:
            raise ValueError("no F2 cluster basins found; inspect the dataset and cluster split")
        # Complete the download, parse and basin build before replacing any input.
        # A failed/empty rebuild therefore leaves working split/index files intact.
        if rebuild:
            staged_manifest = staging / manifest_path.name
            manifest = json.loads(staged_manifest.read_text(encoding="utf-8"))
            manifest["cluster_split_path"] = str(output)
            staged_manifest.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        if not reuse_split:
            os.replace(candidate, output)
        if rebuild:
            os.replace(staging / basin_path.name, basin_path)
            os.replace(staged_manifest, manifest_path)
    return {"path": str(output), "rows": rows, "sha256": cluster_hash,
            "basin_index": str(basin_path), "basins": n_basins}


def inspect_dataset(path: Path, *, target: str, min_rows: int) -> dict[str, object]:
    """Parse the complete target column and return reproducibility metadata."""
    dataset = DockstringDataset.load(path, target=target)
    if len(dataset) < min_rows:
        raise DatasetUnavailable(
            f"DOCKSTRING dataset has only {len(dataset):,} usable {target} rows; "
            f"expected at least {min_rows:,}: {path}"
        )
    return {
        "path": str(path.resolve()),
        "target": target,
        "rows": len(dataset),
        "skipped": dataset.skipped,
        "bytes": path.stat().st_size,
        "sha256": dataset.file_sha256,
    }


def prepare_dataset(
    output: Path,
    *,
    target: str = "F2",
    source: Path | None = None,
    min_rows: int = DEFAULT_MIN_ROWS,
    force: bool = False,
) -> dict[str, object]:
    """Reuse a valid output or atomically replace it with a validated stage."""
    output = output.expanduser().resolve()
    source = source.expanduser().resolve() if source is not None else None
    if min_rows < 1:
        raise ValueError("min_rows must be a positive integer")

    if output.is_file() and not force:
        try:
            report = inspect_dataset(output, target=target, min_rows=min_rows)
        except (DatasetUnavailable, OSError) as exc:
            raise RuntimeError(
                f"existing dataset is invalid; inspect it or rerun with --force: {output} ({exc})"
            ) from exc
        return {"status": "existing", **report}

    if source is not None:
        if not source.is_file():
            raise FileNotFoundError(f"dataset source does not exist: {source}")
        if source == output:
            report = inspect_dataset(output, target=target, min_rows=min_rows)
            return {"status": "existing", **report}

    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, staged_name = tempfile.mkstemp(
        dir=output.parent,
        prefix=output.name + ".",
        suffix=".stage",
    )
    os.close(descriptor)
    staged = Path(staged_name)
    try:
        if source is None:
            download_dataset(staged, confirm=True)
            origin = "official DOCKSTRING dataset URL"
        else:
            shutil.copyfile(source, staged)
            origin = str(source)
        report = inspect_dataset(staged, target=target, min_rows=min_rows)
        os.replace(staged, output)
        report["path"] = str(output)
        return {"status": "prepared", "source": origin, **report}
    finally:
        staged.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    project_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=project_root / "data" / "dockstring-dataset.tsv",
    )
    parser.add_argument(
        "--source",
        type=Path,
        help="copy from this existing file instead of downloading from DOCKSTRING",
    )
    parser.add_argument("--target", default="F2")
    parser.add_argument("--min-rows", type=int, default=DEFAULT_MIN_ROWS)
    parser.add_argument("--with-clusters", action="store_true",
                        help="also stage the public cluster split and build F2 cluster basins")
    parser.add_argument("--cluster-source", type=Path,
                        help="copy this local cluster_split.tsv instead of downloading it")
    parser.add_argument(
        "--force",
        action="store_true",
        help="replace an invalid or obsolete output only after the new stage validates",
    )
    args = parser.parse_args(argv)
    try:
        report = prepare_dataset(
            args.output,
            target=args.target,
            source=args.source,
            min_rows=args.min_rows,
            force=args.force,
        )
        if args.with_clusters:
            report["clusters"] = prepare_clusters(
                Path(report["path"]).parent, report, source=args.cluster_source,
                min_rows=args.min_rows, force=args.force,
            )
    except (DatasetUnavailable, OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"DOCKSTRING dataset preparation failed: {exc}\n")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
