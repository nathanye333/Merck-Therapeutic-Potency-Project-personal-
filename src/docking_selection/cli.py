"""Command line: ``python -m docking_selection <seeds|thresholds|check-dataset|analyze>``.

Exit codes: 0 success, 1 a reported error (one line on stderr), 2 a usage error (argparse).
The DOCKSTRING dataset is never downloaded implicitly; a missing file is an error with a hint.
``check-dataset`` imports the controller's docker lazily, so only that command needs Linux/macOS,
DOCKSTRING, and Open Babel. ``analyze`` is implemented by ``docking_selection.bridge``, which is
also imported lazily so a missing bridge never breaks the other commands.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from .dockstring_data import (DATASET_URL, DatasetUnavailable, DockstringDataset, default_dataset_path,
                              select_seed_portfolio, verify_against_dataset)


class CliError(Exception):
    """A failure to report as one ``error:`` line with exit status 1."""


def _one_line(message):
    return " ".join(str(message).split())


def _resolve_dataset_path(args):
    """The ``--dataset`` path, else DOCKSTRING's default location; the file must already exist."""
    if args.dataset:
        path = Path(args.dataset)
    else:
        try:
            path = default_dataset_path()
        except DatasetUnavailable as exc:
            raise CliError(f"python -m docking_selection {args.command} needs the DOCKSTRING dataset: {exc}") from exc
    if not path.is_file():
        raise CliError(f"python -m docking_selection {args.command} cannot run: DOCKSTRING dataset not found at {path}; "
                       f"download it deliberately from {DATASET_URL} (see "
                       f"docking_selection.dockstring_data.download_dataset(confirm=True)); nothing is downloaded "
                       f"automatically")
    return path


def _load_dataset(args):
    return DockstringDataset.load(_resolve_dataset_path(args), args.target)


def _emit(payload, out):
    """Print sorted-key JSON to stdout, or write it atomically to ``out`` (nothing on stdout then)."""
    text = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if not out:
        sys.stdout.write(text)
        return
    target = Path(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    print(f"wrote {target}", file=sys.stderr)


def build_docker(args):
    """The controller's DOCKSTRING docker for ``check-dataset`` (imported lazily; tests replace this).

    It uses the same settings the controller would, so the comparison measures the pipeline that
    will actually produce this run's scores.
    """
    try:
        from workflow_controller.docking import DockstringDocker
    except ImportError as exc:
        raise CliError("check-dataset needs the workflow controller and DOCKSTRING on Linux, macOS, or WSL "
                       f"(import failed: {_one_line(exc)})") from exc
    try:
        return DockstringDocker(target=args.target, seed=args.docking_seed, pH=args.pH, num_cpus=args.num_cpus,
                                timeout_seconds=args.timeout)
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise CliError(f"cannot start the DOCKSTRING docker: {_one_line(exc)}") from exc


def _cmd_seeds(args):
    portfolio = select_seed_portfolio(_load_dataset(args), n_elite=args.n_elite, n_diverse=args.n_diverse,
                                      top_fraction=args.top_fraction, diverse_fraction=args.diverse_fraction)
    _emit(portfolio, args.out)
    for warning in portfolio["warnings"]:
        print(f"warning: {warning}", file=sys.stderr)  # never hidden by --out: a short portfolio must be noticed
    smiles = [seed["smiles"] for role in ("elite", "diverse") for seed in portfolio["roles"][role]]
    if smiles:
        print('hint: paste into your config as "round": {"seeds": ' + json.dumps(smiles) +
              '} (elite seeds first; scores are DOCKSTRING dataset scores, not local docking results)', file=sys.stderr)
    else:
        print("warning: no seeds were selected; there is nothing to paste into the config", file=sys.stderr)
    return 0


AGREEMENT_WARNING_BELOW = 0.9  # exact InChIKey agreement under which dataset lookups cannot be trusted


def _agreement_warning(agreement):
    """One stderr line when identity matching on this file is unreliable, else None.

    ``lookup`` falls back to the first InChIKey block when the full key differs, so a low exact
    fraction does not break anything loudly; it silently turns parent baselines into
    constitution-only matches. This is the place where that becomes visible.
    """
    fraction = agreement["exact_fraction"]
    if fraction is not None and fraction >= AGREEMENT_WARNING_BELOW:
        return None
    seen = ("no sampled molecule could be parsed" if fraction is None else
            f"only {fraction:.0%} of {agreement['sampled'] - agreement['unparseable']} sampled molecules reproduce "
            f"their file InChIKey")
    return (f"warning: {seen} (below {AGREEMENT_WARNING_BELOW:.0%}), so parent baselines from dataset lookups will "
            f"rest on connectivity-only matches or be unavailable; the 'seeds' output carries the dataset's own scores, "
            f"which can be used instead via the analysis.seed_scores_file config option")


def _cmd_thresholds(args):
    dataset = _load_dataset(args)
    agreement = dataset.key_agreement()
    _emit({"target": dataset.target, "rows": len(dataset), "percentiles": dataset.percentiles(),
           "units": "kcal/mol", "direction": "minimize", "inchikey_agreement": agreement}, None)
    warning = _agreement_warning(agreement)
    if warning:
        print(warning, file=sys.stderr)
    return 0


def _cmd_check_dataset(args):
    dataset = _load_dataset(args)
    result = verify_against_dataset(build_docker(args), dataset, n=args.n, rng_seed=args.rng_seed,
                                    workdir=Path(args.workdir))
    _emit(result, args.out)
    return 0


def _cmd_analyze(args):
    try:
        bridge = importlib.import_module(f"{__package__}.bridge")
    except ImportError as exc:
        raise CliError(f"the analyze command is unavailable: cannot import {__package__}.bridge "
                       f"({_one_line(exc)})") from exc
    return int(bridge.run_cli(args))


COMMANDS = {"seeds": _cmd_seeds, "thresholds": _cmd_thresholds, "check-dataset": _cmd_check_dataset,
            "analyze": _cmd_analyze}


def _dataset_arguments(parser, default_target="F2"):
    parser.add_argument("--dataset", help="path to dockstring-dataset.tsv (default: DOCKSTRING's own location)")
    parser.add_argument("--target", default=default_target, help="target column to use (default: %(default)s)")


def build_parser(*, analyze_arguments=True):
    """The argument parser. ``analyze``'s own arguments come from the bridge (lazy; see ``main``)."""
    parser = argparse.ArgumentParser(prog="python -m docking_selection",
                                     description="Seeds, thresholds, and calibration from the DOCKSTRING dataset, "
                                                 "and post-docking analysis of a controller run.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    seeds = commands.add_parser("seeds", help="choose elite and diverse seed molecules from the dataset")
    _dataset_arguments(seeds)
    seeds.add_argument("--n-elite", type=int, default=3)
    seeds.add_argument("--n-diverse", type=int, default=3)
    seeds.add_argument("--top-fraction", type=float, default=0.01, help="elite seeds come from this top fraction")
    seeds.add_argument("--diverse-fraction", type=float, default=0.10, help="diverse seeds come from this top fraction")
    seeds.add_argument("--out", help="write the JSON here instead of stdout")

    thresholds = commands.add_parser("thresholds", help="score percentiles of the dataset (what 'elite' means)")
    _dataset_arguments(thresholds)

    check = commands.add_parser("check-dataset", help="dock dataset molecules locally and compare with dataset scores")
    _dataset_arguments(check)
    check.add_argument("--n", type=int, default=20, help="molecules to dock")
    check.add_argument("--rng-seed", type=int, default=0, help="seed for choosing the molecules")
    check.add_argument(
        "--docking-seed",
        type=int,
        default=974528263,
        help="Vina seed (DOCKSTRING dataset default; project ground truth)",
    )
    check.add_argument("--pH", type=float, default=7.4)
    check.add_argument("--num-cpus", type=int, default=2)
    check.add_argument("--timeout", type=int, default=300, help="seconds per molecule")
    check.add_argument("--workdir", required=True, help="directory for docking artifacts")
    check.add_argument("--out", help="write the JSON here instead of stdout")

    analyze = commands.add_parser("analyze", help="rank docked molecules and report elites and metrics for a run")
    registered = False
    if analyze_arguments:
        try:
            importlib.import_module(f"{__package__}.bridge").add_cli_arguments(analyze)
            registered = True
        except ImportError:
            pass
    if not registered:
        # Without the bridge's arguments every analyze option is "unrecognized"; `main` tolerates that for this
        # command only, so the clear "unavailable" error is what the user sees.
        analyze.set_defaults(analyze_unavailable=True)
    return parser


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    # Only `analyze` needs the bridge's arguments; other commands must work even if the bridge cannot be imported.
    parser = build_parser(analyze_arguments=bool(argv) and argv[0] == "analyze")
    try:
        args, extra = parser.parse_known_args(argv)
        if extra and not getattr(args, "analyze_unavailable", False):
            parser.error("unrecognized arguments: " + " ".join(extra))
    except SystemExit as exc:  # argparse exits for --help (0) and usage errors (2)
        return exc.code if isinstance(exc.code, int) else 2
    try:
        return COMMANDS[args.command](args)
    except (CliError, DatasetUnavailable, ValueError, OSError) as exc:
        print(f"error: {_one_line(exc)}", file=sys.stderr)
        return 1
