"""ProLIF pose interaction reports → compact designer text.

Builds ``pose_report.json`` beside dockstring ``poses.sdf`` and formats a short
``Pose IFP`` clause for local-worker Designer instructions.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

POSE_REPORT_FILENAME = "pose_report.json"
DEFAULT_MAX_CHARS = 600
# Local instructions are capped at 480 in strategist; allow headroom for Pose IFP.
POSE_INSTRUCTION_TOTAL_CAP = 1000

_INTERACTION_ORDER = (
    "HBDonor",
    "HBAcceptor",
    "Hydrophobic",
    "PiStacking",
    "FaceToFace",
    "EdgeToFace",
    "PiCation",
    "CationPi",
    "Anionic",
    "Cationic",
    "XBDonor",
    "XBAcceptor",
    "VdWContact",
)


def pose_report_path(work_dir: Path | str) -> Path:
    return Path(work_dir) / POSE_REPORT_FILENAME


def _obabel_bin() -> str | None:
    found = shutil.which("obabel")
    if found:
        return found
    # Editable/venv installs often put the binary under site-packages.
    try:
        import openbabel  # noqa: F401

        candidate = Path(openbabel.__file__).resolve().parent / "bin" / "obabel"
        if candidate.is_file():
            return str(candidate)
    except Exception:
        pass
    venv_bin = Path(os.environ.get("VIRTUAL_ENV", "")) / "bin" / "obabel"
    if venv_bin.is_file():
        return str(venv_bin)
    return None


def _pdbqt_to_pdb(pdbqt: Path, pdb_out: Path) -> None:
    obabel = _obabel_bin()
    if obabel is None:
        raise RuntimeError("obabel not found; required to convert DOCKSTRING pdbqt → pdb")
    pdb_out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [obabel, str(pdbqt), "-O", str(pdb_out)],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )


@lru_cache(maxsize=4)
def resolve_f2_receptor_pdb() -> str:
    """Return a cached PDB path for the DOCKSTRING F2 receptor (converted from pdbqt)."""
    from dockstring import load_target

    target = load_target("F2")
    pdbqt = Path(target.pdbqt_path)
    cache_dir = Path(tempfile.gettempdir()) / "merck_pose_reports"
    cache_dir.mkdir(parents=True, exist_ok=True)
    pdb_path = cache_dir / f"F2_receptor_{pdbqt.stat().st_mtime_ns}.pdb"
    if not pdb_path.is_file():
        _pdbqt_to_pdb(pdbqt, pdb_path)
    return str(pdb_path)


@lru_cache(maxsize=2)
def _load_f2_protein():
    """Load F2 receptor as a ProLIF Molecule (cached)."""
    from rdkit import Chem
    import prolif as plf

    plf.exceptions.FragmentedResidueError.on_error = "warn"
    pdb_path = resolve_f2_receptor_pdb()
    mol = Chem.MolFromPDBFile(pdb_path, sanitize=False, removeHs=False)
    if mol is None:
        raise RuntimeError(f"Failed to parse receptor PDB: {pdb_path}")
    Chem.SanitizeMol(
        mol,
        Chem.SANITIZE_ALL ^ Chem.SANITIZE_KEKULIZE ^ Chem.SANITIZE_SETAROMATICITY,
    )
    return plf.Molecule.from_rdkit(mol)


def _load_top_ligand(poses_sdf: Path):
    from rdkit import Chem
    import prolif as plf

    suppl = Chem.SDMolSupplier(str(poses_sdf), removeHs=False)
    lig = next((m for m in suppl if m is not None), None)
    if lig is None:
        raise RuntimeError(f"No readable pose in {poses_sdf}")
    return plf.Molecule.from_rdkit(lig)


def _interactions_from_ifp(ifp_frame: dict) -> dict[str, list[str]]:
    by_type: dict[str, set[str]] = {}
    for (_lig_res, prot_res), interactions in ifp_frame.items():
        if not isinstance(interactions, dict):
            continue
        for name, meta in interactions.items():
            if not meta:
                continue
            by_type.setdefault(str(name), set()).add(str(prot_res))
    return {k: sorted(v) for k, v in sorted(by_type.items())}


def build_pose_report(
    poses_sdf: Path | str,
    *,
    score: float | None = None,
    smiles: str | None = None,
    receptor_pdb: Path | str | None = None,
) -> dict[str, Any]:
    """Run ProLIF IFP on the top pose; never raises (returns status=failed on error)."""
    poses_sdf = Path(poses_sdf)
    base: dict[str, Any] = {
        "schema_version": 1,
        "status": "ok",
        "smiles": smiles,
        "score": score,
        "poses_sdf": str(poses_sdf),
        "tool": "prolif",
        "interactions": {},
        "counts": {},
    }
    try:
        import prolif as plf

        base["tool_version"] = getattr(plf, "__version__", None)
        if receptor_pdb is not None:
            from rdkit import Chem

            plf.exceptions.FragmentedResidueError.on_error = "warn"
            mol = Chem.MolFromPDBFile(str(receptor_pdb), sanitize=False, removeHs=False)
            if mol is None:
                raise RuntimeError(f"Failed to parse receptor PDB: {receptor_pdb}")
            Chem.SanitizeMol(
                mol,
                Chem.SANITIZE_ALL ^ Chem.SANITIZE_KEKULIZE ^ Chem.SANITIZE_SETAROMATICITY,
            )
            protein = plf.Molecule.from_rdkit(mol)
        else:
            protein = _load_f2_protein()
        ligand = _load_top_ligand(poses_sdf)
        fp = plf.Fingerprint()
        fp.run_from_iterable([ligand], protein)
        if not getattr(fp, "ifp", None):
            raise RuntimeError("ProLIF produced empty IFP")
        interactions = _interactions_from_ifp(fp.ifp[0])
        base["interactions"] = interactions
        base["counts"] = {k: len(v) for k, v in interactions.items()}
        return base
    except Exception as exc:
        logger.warning("pose_report failed for %s: %s", poses_sdf, type(exc).__name__)
        return {
            **base,
            "status": "failed",
            "error_type": type(exc).__name__,
            "error": str(exc)[:300],
        }


def format_pose_report_text(
    report: dict[str, Any] | None,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Compact one-line-ish Pose IFP summary for Designer instructions."""
    if not report or report.get("status") != "ok":
        return ""
    score = report.get("score")
    score_s = f"{float(score):.1f}" if type(score) in (int, float) else "?"
    interactions = report.get("interactions") or {}
    if not isinstance(interactions, dict):
        interactions = {}
    parts: list[str] = []
    seen: set[str] = set()
    for key in _INTERACTION_ORDER:
        residues = interactions.get(key)
        if not residues:
            continue
        seen.add(key)
        shown = list(residues)[:6]
        more = len(residues) - len(shown)
        body = ",".join(shown) + (f"+{more}" if more > 0 else "")
        parts.append(f"{key}:{body}")
    for key, residues in interactions.items():
        if key in seen or not residues:
            continue
        shown = list(residues)[:4]
        parts.append(f"{key}:{','.join(shown)}")
    # Explicit missing H-bonds when absent (useful for thrombin-like pockets).
    if not interactions.get("HBDonor") and not interactions.get("HBAcceptor"):
        parts.append("HBond:none")
    body = "; ".join(parts) if parts else "no contacts"
    text = f"Pose IFP (dock={score_s}): {body}"
    if len(text) > max_chars:
        text = text[: max(0, max_chars - 1)].rstrip() + "…"
    return text


def _contact_set(report: dict[str, Any] | None) -> set[tuple[str, str]]:
    if not report or report.get("status") != "ok":
        return set()
    out: set[tuple[str, str]] = set()
    for itype, residues in (report.get("interactions") or {}).items():
        for res in residues or []:
            out.add((str(itype), str(res)))
    return out


def diff_pose_reports(
    parent: dict[str, Any] | None,
    child: dict[str, Any] | None,
    *,
    max_chars: int = 240,
) -> str:
    """Short gained/lost contact line."""
    parent_set = _contact_set(parent)
    child_set = _contact_set(child)
    if not parent_set and not child_set:
        return ""
    gained = sorted(child_set - parent_set)
    lost = sorted(parent_set - child_set)
    bits: list[str] = []
    if gained:
        bits.append("gained " + ", ".join(f"{t}@{r}" for t, r in gained[:5]))
    if lost:
        bits.append("lost " + ", ".join(f"{t}@{r}" for t, r in lost[:5]))
    if not bits:
        return "Pose Δ: contacts unchanged vs parent"
    text = "Pose Δ: " + "; ".join(bits)
    if len(text) > max_chars:
        text = text[: max(0, max_chars - 1)].rstrip() + "…"
    return text


def write_pose_report(
    work_dir: Path | str,
    *,
    score: float | None = None,
    smiles: str | None = None,
    force: bool = False,
) -> dict[str, Any] | None:
    """Build and write pose_report.json under a docking workdir. Returns the report or None."""
    work_dir = Path(work_dir)
    out = pose_report_path(work_dir)
    poses = work_dir / "poses.sdf"
    if not poses.is_file():
        return None
    if out.is_file() and not force:
        try:
            return json.loads(out.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    if score is None or smiles is None:
        result_path = work_dir / "result.json"
        request_path = work_dir / "request.json"
        if score is None and result_path.is_file():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
                score = (result.get("measurement") or {}).get("score")
            except (OSError, json.JSONDecodeError):
                pass
        if smiles is None and request_path.is_file():
            try:
                request = json.loads(request_path.read_text(encoding="utf-8"))
                smiles = request.get("smiles")
            except (OSError, json.JSONDecodeError):
                pass
    report = build_pose_report(poses, score=score, smiles=smiles)
    try:
        out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("could not write %s: %s", out, exc)
    return report


def load_pose_report(work_dir: Path | str) -> dict[str, Any] | None:
    path = pose_report_path(work_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def docking_cache_key(smiles: str, chemistry_signature: Any, docking_signature: Any) -> str:
    """Match workflow_controller.controller._dock key derivation."""
    from workflow_controller.state import digest

    return digest(
        {
            "smiles": smiles,
            "chemistry": chemistry_signature,
            "docking": docking_signature,
        }
    )


def append_pose_text_to_instruction(
    instruction: str | None,
    report: dict[str, Any] | None,
    *,
    parent_report: dict[str, Any] | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    include_parent_delta: bool = True,
    total_cap: int = POSE_INSTRUCTION_TOTAL_CAP,
) -> str:
    """Append Pose IFP (+ optional parent delta) to a designer instruction."""
    text = (instruction or "").strip()
    pose = format_pose_report_text(report, max_chars=max_chars)
    if pose:
        text = f"{text} | {pose}" if text else pose
    if include_parent_delta and parent_report is not None and report is not None:
        delta = diff_pose_reports(parent_report, report)
        if delta:
            text = f"{text} | {delta}" if text else delta
    if len(text) > total_cap:
        text = text[: total_cap - 1].rstrip() + "…"
    return text


def inject_pose_reports_into_workers(
    workers: list[Any],
    *,
    run_dir: Path | str,
    chemistry_signature: Any,
    docking_signature: Any,
    settings: dict[str, Any] | None = None,
) -> list[Any]:
    """Append pose IFP text to local workers that have a cached pose_report.

    ``workers`` may be WorkerPacket models or plain dicts (mutates dicts in place /
    returns updated WorkerPacket list).
    """
    settings = settings or {}
    if not settings.get("enabled"):
        return workers
    run_dir = Path(run_dir)
    max_chars = int(settings.get("max_chars", DEFAULT_MAX_CHARS))
    include_delta = bool(settings.get("include_parent_delta", True))
    out: list[Any] = []
    for worker in workers:
        is_dict = isinstance(worker, dict)
        mode = worker.get("mode") if is_dict else getattr(worker, "mode", None)
        smiles = worker.get("smiles") if is_dict else getattr(worker, "smiles", None)
        instruction = (
            worker.get("instruction") if is_dict else getattr(worker, "instruction", None)
        )
        if mode != "local" or not smiles:
            out.append(worker)
            continue
        try:
            key = docking_cache_key(smiles, chemistry_signature, docking_signature)
        except Exception:
            out.append(worker)
            continue
        report = load_pose_report(run_dir / "docking" / key)
        if report is None:
            # Best-effort build if poses exist but report was never written.
            work = run_dir / "docking" / key
            if (work / "poses.sdf").is_file():
                report = write_pose_report(work, smiles=smiles)
        if not report or report.get("status") != "ok":
            out.append(worker)
            continue
        parent_report = None
        if include_delta:
            parent_smiles = None
            if is_dict:
                parent_smiles = worker.get("parent_smiles")
            else:
                parent_smiles = getattr(worker, "parent_smiles", None)
            if parent_smiles:
                try:
                    pkey = docking_cache_key(
                        parent_smiles, chemistry_signature, docking_signature
                    )
                    parent_report = load_pose_report(run_dir / "docking" / pkey)
                except Exception:
                    parent_report = None
        new_instruction = append_pose_text_to_instruction(
            instruction,
            report,
            parent_report=parent_report,
            max_chars=max_chars,
            include_parent_delta=include_delta,
        )
        if is_dict:
            worker = {**worker, "instruction": new_instruction}
            out.append(worker)
        else:
            out.append(worker.model_copy(update={"instruction": new_instruction}))
    return out


def backfill_run_pose_reports(
    run_dir: Path | str,
    *,
    force: bool = False,
    limit: int | None = None,
) -> dict[str, int]:
    """Write missing pose_report.json for docking workdirs under a run."""
    run_dir = Path(run_dir)
    docking = run_dir / "docking"
    stats = {"scanned": 0, "written": 0, "skipped": 0, "failed": 0}
    if not docking.is_dir():
        return stats
    dirs = sorted(p for p in docking.iterdir() if p.is_dir())
    if limit is not None:
        dirs = dirs[: int(limit)]
    for work in dirs:
        stats["scanned"] += 1
        if not (work / "poses.sdf").is_file():
            stats["skipped"] += 1
            continue
        out = pose_report_path(work)
        if out.is_file() and not force:
            stats["skipped"] += 1
            continue
        report = write_pose_report(work, force=force)
        if report is None:
            stats["skipped"] += 1
        elif report.get("status") == "ok":
            stats["written"] += 1
        else:
            stats["failed"] += 1
    return stats


def proposal_passes_pose_gate(
    proposal: dict[str, Any],
    *,
    run_dir: Path | str | None = None,
    min_ifp_similarity: float = 0.35,
) -> bool:
    """Soft pose gate for planner tool children.

    Returns True when no parent pose/IFP is available (do not drop). When a
    parent workdir pose_report exists, currently still returns True — full IFP
    Tanimoto vs parent is a follow-on; this hook keeps the tool registry live.
    """
    del proposal, run_dir, min_ifp_similarity  # reserved for IFP compare
    return True
