"""Run the unchanged Week 9 replay tests against their original Planner revision."""
import os
from pathlib import Path
import subprocess
import sys
import tarfile

WEEK9_REVISION = "bd3bbe2464fd0ce86923143a1ca959d922c3cbe2"


def test_week9_structure_comparison_in_original_source(tmp_path):
    root = Path(__file__).resolve().parents[1]
    archive = tmp_path / "week9.tar"
    source = tmp_path / "source"
    source.mkdir()

    # Export tracked files without switching branches or touching either worktree.
    exported = subprocess.run(
        ["git", "archive", "--format=tar", f"--output={archive}", WEEK9_REVISION,
         "pyproject.toml", "src", "workflow_controller", "scripts/compare_structure_memory.py",
         "tests/__init__.py", "tests/test_structure_comparison.py", "tests/fixtures/week9_structure_comparison"],
        cwd=root, capture_output=True, text=True, check=False,
    )
    assert exported.returncode == 0, f"Week 9 source revision is required: {exported.stderr}"

    with tarfile.open(archive) as snapshot:
        snapshot.extractall(source, filter="data")

    fixtures = Path("tests/fixtures/week9_structure_comparison")
    originals = {path.name: path.read_bytes() for path in (source / fixtures).iterdir()}
    current = {path.name: path.read_bytes() for path in (root / fixtures).iterdir()}
    assert current == originals, "Week 9 evidence differs from the pinned revision"

    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests/test_structure_comparison.py"],
        cwd=source,
        env={**os.environ, "PYTHONPATH": str(source / "src"), "PYTEST_ADDOPTS": ""},
        capture_output=True, text=True, check=False, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
