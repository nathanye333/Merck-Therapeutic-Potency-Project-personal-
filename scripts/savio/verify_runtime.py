#!/usr/bin/env python3
"""Check Savio dependencies and config inputs without API calls or docking.

``inputs`` uses only the standard library and never reads a dotenv file.
``runtime`` also checks the existing model adapters' contracts; it does not
construct an LLM generator or change any experiment settings.
"""
from __future__ import annotations

import argparse
import csv
from importlib import metadata, util
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib


REQUIRED_DISTRIBUTIONS = (
    "chemprop", "dockstring", "openbabel-wheel", "rdkit", "torch", "numpy",
    "pandas", "scikit-learn", "scipy", "xgboost", "openai", "pydantic",
    "python-dotenv", "rich", "prolif", "MDAnalysis",
)


def _json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return value


def _block(data: dict, name: str) -> dict:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _default_dataset_path() -> Path:
    # DOCKSTRING 0.3.4's get_dataset_path() uses this package-relative path.
    # find_spec on the top-level package does not import RDKit or download data.
    spec = util.find_spec("dockstring")
    if spec is None or spec.origin is None:
        raise ValueError("Cannot locate the default DOCKSTRING dataset; install the runtime "
                         "or set dockstring_dataset.path explicitly")
    return Path(spec.origin).parent / "resources" / "dataset" / "dockstring-dataset.tsv"


def _dataset_probe(path: Path, target: str) -> dict:
    """Check TSV structure and at least one usable score, without loading it all."""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)
        names = [name.strip() for name in next(reader, [])]
        lower = [name.lower() for name in names]
        key = lower.index("inchikey") if "inchikey" in lower else 0
        smiles = lower.index("smiles") if "smiles" in lower else 1
        if len(names) < 3 or target not in names or key == smiles:
            raise ValueError(f"DOCKSTRING dataset lacks identifier/SMILES/{target} columns: {path}")
        score = names.index(target)
        if score in (key, smiles):
            raise ValueError(f"DOCKSTRING target collides with an identifier column: {path}")
        for row in reader:
            if len(row) <= max(key, smiles, score) or not row[key].strip() or not row[smiles].strip():
                continue
            try:
                finite = math.isfinite(float(row[score]))
            except ValueError:
                continue
            if finite:
                return {"path": str(path), "target": target, "usable_score_found": True,
                        "bytes": path.stat().st_size}
    raise ValueError(f"DOCKSTRING dataset has no usable {target} scores: {path}")


def verify_config_inputs(config_path: Path, *, seeds_file: Path | None = None) -> dict:
    """Check inputs using the controller's config-relative path rules.

    Missing context documents and an initially absent global backtrack archive
    are allowed by the controller, and are reported rather than invented.
    """
    config_path = config_path.expanduser().resolve()
    data = _json(config_path)
    required: dict[str, str] = {}
    warnings: list[str] = []

    def relative(value, label: str, *, expand: bool = True) -> Path:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{label} must be a nonempty path string")
        path = Path(value).expanduser() if expand else Path(value)
        return (config_path.parent / path).resolve()

    def require(path: Path, label: str) -> Path:
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"Missing or empty {label}: {path}")
        required[label] = str(path)
        return path

    def configured(block: dict, key: str, label: str) -> Path:
        return require(relative(block.get(key), label), label)

    mode = data.get("mode")
    if mode not in {"demo", "live", "fixed_live", "team", "team_fixed"}:
        raise ValueError("mode must be demo, live, fixed_live, team, or team_fixed")
    round_block = _block(data, "round")
    if round_block.get("seeds_file") is not None:
        configured(round_block, "seeds_file", "round.seeds_file")
    if seeds_file is not None:
        # run_rounds loads config first, then applies this CWD-relative override.
        require(seeds_file.expanduser().resolve(), "--seeds-file")
    if mode in {"team", "team_fixed"}:
        scoring = _block(data, "scoring")
        configured(scoring, "model_path", "scoring.model_path")
        metadata_path = configured(scoring, "metadata_path", "scoring.metadata_path")
        _json(metadata_path)
    elif mode in {"live", "fixed_live"}:
        directory = relative(data.get("model_dir"), "model_dir")
        for name in ("run_manifest.json", "f2_morgan_xgboost.json", "molecules_and_splits.csv"):
            require(directory / name, f"model_dir/{name}")
    if mode in {"demo", "fixed_live", "team_fixed"}:
        configured(data, "proposals_file", "proposals_file")
    analysis = _block(data, "analysis")
    if analysis.get("seed_scores_file") is not None:
        configured(analysis, "seed_scores_file", "analysis.seed_scores_file")

    dataset_report = None
    if data.get("dockstring_dataset") is not None:
        dataset = _block(data, "dockstring_dataset")
        dataset_path = (relative(dataset["path"], "dockstring_dataset.path")
                        if dataset.get("path") is not None else _default_dataset_path())
        require(dataset_path, "dockstring_dataset.path")
        dataset_report = _dataset_probe(dataset_path, round_block.get("target", "F2"))
        for key in ("cluster_split_path", "basin_index_path"):
            if dataset.get(key) is not None:
                label = f"dockstring_dataset.{key}"
                optional = relative(dataset[key], label)
                # The existing planner falls back to the dataset when these
                # acceleration inputs are absent; preflight keeps that behavior.
                if optional.is_file() and optional.stat().st_size:
                    required[label] = str(optional)
                else:
                    warnings.append(f"Optional {label} is missing or empty; planner uses its existing fallback: {optional}")

    if "potency" in data:
        directory = relative(_block(data, "potency").get("model_dir"), "potency.model_dir")
        manifest = _json(require(directory / "manifest.json", "potency/manifest.json"))
        for entry in manifest.get("members", []):
            name = entry["file"]
            member = (directory / name).resolve()
            if not member.is_relative_to(directory):
                raise ValueError(f"Potency member escapes its bundle: {name}")
            require(member, f"potency/{name}")
        for name in ("evaluation.json", "training_reference.json"):
            require(directory / name, f"potency/{name}")

    context = _block(_block(data, "evaluation"), "context")
    # Critic context settings intentionally do not expand '~', unlike load_config.
    if context.get("dataset_dir") is not None and context.get("neighbors_per_molecule", 3):
        directory = relative(context["dataset_dir"], "evaluation.context.dataset_dir", expand=False)
        for name in ("dataset.json", "splits.json"):
            require(directory / name, f"context.dataset_dir/{name}")
    if context.get("assay_snapshot_dir") is not None:
        directory = relative(context["assay_snapshot_dir"], "evaluation.context.assay_snapshot_dir", expand=False)
        for name in ("activity.json", "assay.json"):
            require(directory / name, f"context.assay_snapshot_dir/{name}")
        source = relative(context.get("dataset_dir"), "evaluation.context.dataset_dir", expand=False)
        require(source / "curation_report.json", "context.dataset_dir/curation_report.json")
        # AssayArchive also uses these when neighbor retrieval is disabled.
        for name in ("dataset.json", "splits.json"):
            require(source / name, f"context.dataset_dir/{name}")
    for name in context.get("documents", []):
        document = relative(name, "evaluation.context.documents", expand=False)
        if not document.is_file():
            warnings.append(f"Optional Critic context document is missing: {document}")

    planner = _block(data, "planner")
    if planner.get("global_backtrack_path") is not None:
        archive = relative(planner["global_backtrack_path"], "planner.global_backtrack_path")
        if not archive.exists():
            warnings.append(f"Global backtrack archive starts empty: {archive}")
    docking = _block(data, "docking")
    for name, default in (("num_cpus", 2), ("max_workers", 1)):
        if type(docking.get(name, default)) is not int or docking.get(name, default) < 1:
            raise ValueError(f"docking.{name} must be a positive integer")
    cpus = docking.get("num_cpus", 2) * docking.get("max_workers", 1) if mode != "demo" else 1
    if "potency" in data:
        cpus = max(cpus, 4)  # Existing potency inference sets Torch's threads to four.
    report = {"config": str(config_path), "mode": mode, "files": required,
              "output_root": str(relative(data.get("output_root", "../runs"), "output_root")),
              "minimum_cpus": cpus, "warnings": warnings}
    if dataset_report is not None:
        report["dockstring_dataset"] = dataset_report
    return report


def distribution_versions(project_root: Path) -> dict[str, str]:
    pins = {}
    for line in (project_root / "requirements.txt").read_text().splitlines():
        item = line.split("#", 1)[0].strip()
        if "==" in item:
            name, expected = item.split("==", 1)
            pins[name] = expected
    project = tomllib.loads((project_root / "pyproject.toml").read_text())
    for group in ("scoring", "docking", "potency"):
        for item in project["project"]["optional-dependencies"][group]:
            if "==" in item:
                name, expected = item.split("==", 1)
                pins[name] = expected
    found = {}
    problems = []
    for name in REQUIRED_DISTRIBUTIONS:
        try:
            found[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            problems.append(f"{name} is missing")
            continue
        # CPU wheels may append a local build tag, e.g. torch 2.x.y+cpu.
        if name in pins and found[name].split("+", 1)[0] != pins[name]:
            problems.append(f"{name}={found[name]} (requirements need {pins[name]})")
    if problems:
        raise ValueError("Runtime dependency mismatch: " + "; ".join(problems))
    return found


def _run(command: list[str], *, timeout: int = 60) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True,
                          timeout=timeout).stdout.strip()


def installation_checks(project_root: Path) -> dict:
    versions = distribution_versions(project_root)
    import numpy as np
    import pandas as pd
    import torch
    from chemprop import models, nn
    from dockstring import list_all_target_names, load_target
    from dockstring.utils import get_vina_path
    from openbabel import openbabel
    from rdkit import Chem
    from rdkit.Chem import rdDistGeom, rdFingerprintGenerator
    import MDAnalysis  # noqa: F401
    import prolif  # noqa: F401
    import xgboost  # noqa: F401

    molecule = Chem.MolFromSmiles("CCO")
    if molecule is None or not rdFingerprintGenerator.GetMorganGenerator().GetFingerprint(molecule).GetNumOnBits():
        raise ValueError("RDKit molecule/fingerprint probe failed")
    if not hasattr(rdDistGeom.ETKDGv3(), "timeout"):
        raise ValueError("RDKit lacks the embedding timeout required by this branch")
    if float(torch.tensor([2.0]) @ torch.tensor([3.0])) != 6.0:
        raise ValueError("Torch tensor probe failed")
    if pd.DataFrame({"x": np.array([1.0, 2.0])})["x"].sum() != 3.0:
        raise ValueError("NumPy/pandas probe failed")
    if not hasattr(models, "MPNN") or not hasattr(nn, "BondMessagePassing"):
        raise ValueError("ChemProp 2.x construction API is unavailable")
    converter = openbabel.OBConversion()
    ob_molecule = openbabel.OBMol()
    if not converter.SetInFormat("smi") or not converter.ReadString(ob_molecule, "CCO"):
        raise ValueError("Open Babel SMILES probe failed")
    if "F2" not in list_all_target_names():
        raise ValueError("DOCKSTRING F2 target is missing")
    target = load_target("F2")
    if not target.pdbqt_path.is_file() or not target.conf_path.is_file():
        raise ValueError("DOCKSTRING F2 receptor/config assets are missing")
    vina = Path(get_vina_path())
    _run([str(vina), "--help"])
    # The controller's docking subprocess PATH retains only env bin + os.defpath.
    # Checking this exact path catches module-only obabel installations.
    dock_path = str(Path(sys.executable).parent) + os.pathsep + os.defpath
    obabel = shutil.which("obabel", path=dock_path)
    if obabel is None:
        raise ValueError("obabel must be installed in the Python environment's bin directory")
    obabel_version = _run([obabel, "-V"])
    if not obabel_version.startswith("Open Babel 3.1"):
        raise ValueError(f"DOCKSTRING requires Open Babel 3.1: {obabel_version}")
    if not shutil.which("chemprop"):
        raise ValueError("chemprop is not on PATH")
    return {"versions": versions, "vina": str(vina), "obabel": obabel_version}


def model_contract_checks(config_path: Path) -> list[str]:
    """Use the unchanged adapters to check hashes, versions and feature contracts."""
    data = _json(config_path)

    def relative(value):
        return (config_path.parent / Path(value).expanduser()).resolve()

    checked = []
    if data["mode"] in {"team", "team_fixed"}:
        from workflow_controller.team_scoring import ChempropPredictor
        settings = dict(data["scoring"])
        for key in ("model_path", "metadata_path"):
            settings[key] = relative(settings[key])
        ChempropPredictor(**settings)
        checked.append("ChemProp checkpoint and metadata")
    elif data["mode"] in {"live", "fixed_live"}:
        from workflow_controller.adapters import Week1Predictor
        Week1Predictor(relative(data["model_dir"]), _block(data, "round").get("target", "F2"))
        checked.append("week-1 model")
    if "potency" in data:
        from workflow_controller.potency import PotencyPredictor
        PotencyPredictor(relative(data["potency"]["model_dir"]))
        checked.append("pIC50 ensemble manifest and artifact hashes")
    return checked


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("inputs", "install", "runtime"), default="install")
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--config", type=Path)
    parser.add_argument("--seeds-file", type=Path)
    args = parser.parse_args(argv)
    project_root = args.project_root.expanduser().resolve()
    if not (project_root / "pyproject.toml").is_file():
        parser.error(f"Not a project root: {project_root}")
    if args.mode == "inputs" and args.config is None:
        parser.error("--config is required in inputs mode")
    for directory in (project_root, project_root / "src"):
        sys.path.insert(0, str(directory))
    report = {"status": "ok", "mode": args.mode, "python": sys.version.split()[0]}
    if args.config is not None:
        report["inputs"] = verify_config_inputs(args.config, seeds_file=args.seeds_file)
        allocated = os.environ.get("SLURM_CPUS_PER_TASK")
        if allocated and int(allocated) < report["inputs"]["minimum_cpus"]:
            raise ValueError(f"Job has {allocated} CPUs/task; unchanged config/runtime needs at least "
                             f"{report['inputs']['minimum_cpus']}")
    if args.mode in {"install", "runtime"}:
        print("[verify] Checking installed versions and native executables...", flush=True)
        report["installation"] = installation_checks(project_root)
    if args.mode == "runtime" and args.config is not None:
        report["models"] = model_contract_checks(args.config.expanduser().resolve())
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, ImportError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Savio verification failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
