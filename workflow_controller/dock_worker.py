"""Isolated native docking worker, adapted from merck-f2-week1/f2_dock_worker.py."""
import hashlib
from importlib.metadata import version
import json
from pathlib import Path
import platform
import subprocess
import sys


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main():
    from dockstring import load_target
    from dockstring.utils import get_vina_path
    from rdkit import Chem
    if sys.argv[1] == "--describe":
        target = load_target(sys.argv[2])
        print(json.dumps({"dockstring": version("dockstring"), "rdkit": version("rdkit"),
                          "openbabel": subprocess.run(["obabel", "-V"], capture_output=True, text=True,
                                                      check=True, timeout=10).stdout.strip(),
                          "receptor_sha256": sha256(target.pdbqt_path),
                          "box_sha256": sha256(target.conf_path), "vina_sha256": sha256(get_vina_path()),
                          "platform": platform.platform()}))
        return
    import math
    request_path = Path(sys.argv[1])
    request = json.loads(request_path.read_text())
    work = request_path.parent
    mol = Chem.MolFromSmiles(request["smiles"])
    if mol is None:
        raise ValueError("Invalid molecule")
    smiles = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
    if any(c in smiles for c in ['"', "'", '$', '`', '\n', '\r']):
        raise ValueError("Unsupported canonical SMILES characters")
    target = load_target(request["target"], working_dir=str(work))
    score, details = target.dock(smiles, pH=request["pH"], seed=request["seed"], num_cpus=request["num_cpus"])
    if score is None or not math.isfinite(float(score)):
        raise ValueError("Docking returned no finite score")
    ligand = details.get("ligand")
    if ligand is None or not ligand.GetNumConformers():
        raise ValueError("Docking returned no poses")
    pose_path = work / "poses.sdf"
    with Chem.SDWriter(str(pose_path)) as writer:
        for conformer in ligand.GetConformers():
            writer.write(ligand, confId=conformer.GetId())
    result = {"measurement": {"score": float(score), "endpoint": request["target"] + "_docking_score",
                              "units": "kcal/mol", "direction": "minimize"},
              "artifacts": {"poses": str(pose_path), "log": str(work / "worker.log")},
              "pose_count": ligand.GetNumConformers(), "request_sha256": sha256(request_path),
              "is_synthetic": False}
    temporary = work / "result.json.tmp"
    temporary.write_text(json.dumps(result, allow_nan=False, indent=2))
    temporary.replace(work / "result.json")


if __name__ == "__main__":
    main()
