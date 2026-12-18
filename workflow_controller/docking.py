"""DOCKSTRING adapter with bounded processes and settings-aware recovery."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys

from .contracts import DOCKSTRING_DEFAULT_SEED, Measurement
from .state import file_hash, write_json


def split_docking_config(block):
    """Separate runtime concurrency from DockstringDocker constructor kwargs.

    ``max_workers`` controls how many ligands the controller docks concurrently; it does not
    change Vina scores, so it is kept off the docker signature / cache key.
    """
    data = dict(block or {})
    max_workers = data.pop("max_workers", 1)
    # Vina seed comes from RoundConfig.seed; ignore a duplicate docking.seed if present.
    data.pop("seed", None)
    if type(max_workers) is not int or isinstance(max_workers, bool) or max_workers < 1:
        raise ValueError("docking.max_workers must be an integer >= 1")
    return data, max_workers


class DockstringDocker:
    """Run native docking in a separate process with a timeout and recoverable artifacts."""
    def __init__(
        self,
        target="F2",
        seed=DOCKSTRING_DEFAULT_SEED,
        pH=7.4,
        num_cpus=2,
        timeout_seconds=300,
        python=None,
    ):
        if os.name != "posix":
            raise RuntimeError("Use Linux, macOS, or WSL for process-group cleanup")
        if not 0 <= pH <= 14 or num_cpus < 1 or timeout_seconds < 1:
            raise ValueError("Invalid docking settings")
        # Preserve the virtualenv path; resolving a symlink loses its bin directory.
        self.python = str(Path(python or sys.executable).expanduser().absolute())
        self.worker = Path(__file__).with_name("dock_worker.py")
        self.settings = {"target": target, "seed": seed, "pH": pH, "num_cpus": num_cpus}
        self.timeout = timeout_seconds
        description = subprocess.run([self.python, str(self.worker), "--describe", target],
                                     env=self.environment(), capture_output=True, text=True, timeout=60)
        if description.returncode:
            raise RuntimeError("Docking preflight failed; check DOCKSTRING, Open Babel, and target installation")
        # Worker contents are part of cache identity, so even comment edits to that file change it.
        self.signature = {"backend": "dockstring_worker_v1", **self.settings,
                          "timeout_seconds": timeout_seconds, "environment": json.loads(description.stdout),
                          "worker_sha256": file_hash(self.worker), "is_synthetic": False}

    def environment(self):
        # Chemistry subprocesses do not receive API keys or unrelated project secrets.
        env = {k: os.environ[k] for k in ("HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT") if k in os.environ}
        env["PATH"] = str(Path(self.python).parent) + os.pathsep + os.defpath
        return env

    def request(self, smiles):
        return {**self.settings, "smiles": smiles, "backend_signature": self.signature}

    def recover(self, canonical_smiles, workdir):
        """Read and validate an existing result; never launch a replacement calculation."""
        request, result = workdir / "request.json", workdir / "result.json"
        if not request.exists() or not result.exists():
            return None
        if json.loads(request.read_text()) != self.request(canonical_smiles):
            raise ValueError("Docking artifact settings differ from the requested calculation")
        value = json.loads(result.read_text())
        Measurement(**value["measurement"])
        if value["request_sha256"] != file_hash(request):
            raise ValueError("Docking result does not match its request")
        if not Path(value["artifacts"]["poses"]).is_file():
            raise ValueError("Docking poses are missing")
        return value

    def dock(self, canonical_smiles, workdir):
        request = workdir / "request.json"
        write_json(request, self.request(canonical_smiles))
        with (workdir / "worker.log").open("w") as log:
            # A separate process group lets interruption cleanup stop the worker and its children.
            process = subprocess.Popen([self.python, str(self.worker), str(request)],
                                       stdout=log, stderr=subprocess.STDOUT, env=self.environment(),
                                       start_new_session=True)
            try:
                process.wait(timeout=self.timeout)
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                raise
        if process.returncode:
            raise RuntimeError("DOCKSTRING worker failed; inspect worker.log")
        result = self.recover(canonical_smiles, workdir)
        if result is None:
            raise ValueError("DOCKSTRING produced no complete result")
        return result
