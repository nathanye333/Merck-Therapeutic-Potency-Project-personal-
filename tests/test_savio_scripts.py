"""Exercise Slurm boundaries with mock commands; never install or call an LLM."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _shell_path(path: Path) -> str:
    value = path.resolve().as_posix()
    if os.name == "nt" and len(value) > 2 and value[1] == ":":
        return f"/{value[0].lower()}{value[2:]}"
    return value


@pytest.fixture(scope="module")
def bash():
    candidates = (
        [r"C:\Program Files\Git\bin\bash.exe", shutil.which("bash")]
        if os.name == "nt"
        else [shutil.which("bash")]
    )
    for executable in candidates:
        if not executable or not Path(executable).is_file():
            continue
        try:
            result = subprocess.run(
                [executable, "--noprofile", "--norc", "-c", "printf bash-ready"],
                capture_output=True, text=True, timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0 and result.stdout == "bash-ready":
            return executable
    pytest.skip("A functioning Bash is required for Slurm mock integration tests")


@pytest.fixture
def posix_locks(bash):
    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", "command -v flock"],
        capture_output=True, text=True, timeout=15,
    )
    if result.returncode != 0:
        pytest.skip("Linux flock is required for compute-node lifecycle tests")


def _write_script(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + content, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def _recorded(path: Path) -> list[str]:
    return path.read_bytes().decode().rstrip("\0").split("\0") if path.exists() else []


@pytest.fixture
def cluster(tmp_path, bash):
    scratch = tmp_path / "scratch"
    project = scratch / "project with spaces"
    scripts = project / "scripts" / "savio"
    scripts.parent.mkdir(parents=True)
    shutil.copytree(ROOT / "scripts" / "savio", scripts)
    (project / "pyproject.toml").write_text("[project]\nname='mock-project'\n", encoding="utf-8")
    (project / "configs").mkdir()
    (project / "configs" / "team-planner-critic.json").write_text("{}", encoding="utf-8")
    commands = tmp_path / "commands"
    capture = tmp_path / "sbatch-args"
    _write_script(commands / "sbatch", '''
printf '%s\\0' "$@" > "$SBATCH_CAPTURE"
for argument in "$@"; do
    case "$argument" in
        --output=*) test -d "$(dirname -- "${argument#*=}")" || exit 66 ;;
    esac
done
printf '31415;mock-cluster\\n'
exit "${SBATCH_STATUS:-0}"
''')
    # Even a broken allocation guard must never reach a real package installer.
    for command in ("conda", "module", "pip", "python", "curl", "wget"):
        _write_script(commands / command, "exit 99\n")
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("SAVIO_", "SLURM_", "SBATCH_"))
    }
    env.update({
        "SAVIO_SCRATCH_ROOT": _shell_path(scratch),
        "SAVIO_PROJECT_ROOT": _shell_path(project),
        "SBATCH_CAPTURE": _shell_path(capture),
        "TEST_BIN": _shell_path(commands),
        # Git Bash must preserve arguments as written when mocking Slurm.
        "MSYS2_ARG_CONV_EXCL": "*",
    })

    def run(script, *args, extra_env=None):
        active_env = env | (extra_env or {})
        return subprocess.run(
            [bash, "--noprofile", "--norc", "-c",
             'export PATH="$TEST_BIN:$PATH"; exec bash "$@"',
             "savio-test", _shell_path(scripts / script), *args],
            cwd=project, env=active_env, capture_output=True, text=True, timeout=30,
        )

    return project, commands, capture, run


def test_setup_is_one_sbatch_submission_without_models_or_credentials(cluster):
    project, _, capture, run = cluster
    result = run("submit_setup.sh", "--account", "test-account")
    assert result.returncode == 0, result.stderr
    args = _recorded(capture)
    assert "--account=test-account" in args
    assert "--partition=savio3_htc" in args
    assert "--nodes=1" in args and "--ntasks=1" in args
    assert "--cpus-per-task=1" in args
    assert "--time=12:00:00" in args
    assert any(value.endswith("/setup.sh") for value in args)
    assert (project / ".savio" / "logs").is_dir()
    assert "31415" in result.stdout
    assert not (project / "models").exists()
    assert not (project / ".env").exists()


def test_submit_preserves_command_arguments_and_slurm_overrides(cluster):
    _, _, capture, run = cluster
    command = ["python", "scripts/run_rounds.py", "--config", "configs/my experiment.local.json",
               "--run-id", "quoted 'run' $literal", "--rounds", "7"]
    result = run(
        "submit.sh", "--account", "test-account", "--partition", "savio4_htc",
        "--qos", "my-qos", "--cpus", "6", "--mem", "20G",
        "--time", "03:00:00", "--dependency", "afterok:123", "--", *command,
    )
    assert result.returncode == 0, result.stderr
    args = _recorded(capture)
    assert "--partition=savio4_htc" in args
    assert "--qos=my-qos" in args
    assert "--cpus-per-task=6" in args
    assert "--mem=20G" in args
    assert "--time=03:00:00" in args
    assert "--dependency=afterok:123" in args
    assert args[-len(command):] == command


def test_default_round_allocation_covers_unchanged_potency_thread_count(cluster):
    _, _, capture, run = cluster
    result = run("submit.sh", "--account", "test-account")
    assert result.returncode == 0, result.stderr
    assert "--cpus-per-task=4" in _recorded(capture)


@pytest.mark.parametrize("script", ["submit_setup.sh", "submit.sh"])
def test_sbatch_failure_is_reported_as_failure(cluster, script):
    _, _, _, run = cluster
    result = run(script, "--account", "test-account", extra_env={"SBATCH_STATUS": "17"})
    assert result.returncode == 17


@pytest.mark.parametrize("script", ["setup.sh", "job.sh"])
def test_compute_work_refuses_login_shell(cluster, script):
    _, _, _, run = cluster
    result = run(script)
    assert result.returncode != 0
    assert "sbatch" in result.stderr.lower() or "slurm" in result.stderr.lower()


@pytest.mark.parametrize("script", ["submit_setup.sh", "submit.sh"])
def test_invalid_cpu_count_fails_before_submission(cluster, script):
    _, _, capture, run = cluster
    result = run(script, "--account", "test-account", "--cpus", "0")
    assert result.returncode != 0
    assert not capture.exists()


def test_round_submission_passes_driver_arguments_without_interpreting_them(cluster):
    _, _, capture, run = cluster
    driver_args = ["--rounds", "8", "--config", "configs/experiment with spaces.local.json",
                   "--env-file", "private keys.env", "--run-id", "saved-run"]
    result = run("submit_rounds.sh", "--account", "test-account", "--cpus", "4", "--", *driver_args)
    assert result.returncode == 0, result.stderr
    args = _recorded(capture)
    assert "--cpus-per-task=4" in args
    assert args[-len(driver_args):] == driver_args
    assert any(value.endswith("rounds.sh") for value in args)


def _mock_python(commands: Path, capture: Path):
    _write_script(commands / "python", '''
printf '__CALL__\\0' >> "$PYTHON_CAPTURE"
printf '%s\\0' "$@" >> "$PYTHON_CAPTURE"
case "${1:-}" in
    *verify_runtime.py) exit "${PREFLIGHT_STATUS:-0}" ;;
esac
exit "${DRIVER_STATUS:-0}"
''')
    return {"PYTHON_CAPTURE": _shell_path(capture)}


def _python_calls(capture: Path) -> list[list[str]]:
    calls = []
    for value in _recorded(capture):
        if value == "__CALL__":
            calls.append([])
        else:
            calls[-1].append(value)
    return calls


def test_round_job_preflights_then_forwards_original_options(cluster, tmp_path):
    _, commands, _, run = cluster
    capture = tmp_path / "python-args"
    env = _mock_python(commands, capture)
    driver_args = ["--config", "configs/my experiment.local.json", "--env-file", "keys.env",
                   "--rounds", "3", "--run-id", "saved 'run' $id"]
    result = run("rounds.sh", *driver_args, extra_env=env)
    assert result.returncode == 0, result.stderr
    calls = _python_calls(capture)
    assert len(calls) == 2
    assert calls[0][0].endswith("verify_runtime.py")
    assert "inputs" in calls[0]
    assert any(value.endswith("configs/my experiment.local.json") for value in calls[0])
    assert calls[1][0].endswith("run_rounds.py")
    assert calls[1][1:] == driver_args


def test_preflight_failure_prevents_any_round_execution(cluster, tmp_path):
    _, commands, _, run = cluster
    capture = tmp_path / "python-args"
    env = _mock_python(commands, capture) | {"PREFLIGHT_STATUS": "9"}
    result = run("rounds.sh", "--rounds", "1", extra_env=env)
    assert result.returncode == 9
    calls = _python_calls(capture)
    assert len(calls) == 1 and calls[0][0].endswith("verify_runtime.py")


def test_round_defaults_keep_upstream_config_and_env_conventions(cluster, tmp_path):
    _, commands, _, run = cluster
    capture = tmp_path / "python-args"
    result = run("rounds.sh", "--rounds", "1", extra_env=_mock_python(commands, capture))
    assert result.returncode == 0, result.stderr
    args = _python_calls(capture)[-1]
    assert args[args.index("--config") + 1] == "configs/team-planner-critic.json"
    assert args[args.index("--env-file") + 1] == ".env"
    assert args[args.index("--rounds") + 1] == "1"


@pytest.mark.parametrize("exit_code", [0, 23])
def test_allocated_job_uses_environment_resources_and_cleans_temporary_files(cluster, tmp_path, exit_code, posix_locks):
    project, _, _, run = cluster
    capture = tmp_path / "job-environment"
    _write_script(project / ".savio" / "env" / "bin" / "python", '''
test -d "$TMPDIR"
printf '%s\\0' "$PWD" "$TMPDIR" "$OMP_NUM_THREADS" "$MKL_NUM_THREADS" \\
    "$OPENBLAS_NUM_THREADS" "$NUMEXPR_NUM_THREADS" "${PYTHONHOME-unset}" \\
    "${PYTHONPATH-unset}" "$@" > "$PROBE_CAPTURE"
exit "$PROBE_STATUS"
''')
    (project / ".savio" / "env" / ".savio-ready").write_text("verified\n", encoding="utf-8")
    result = run("job.sh", "python", "driver path.py", "argument with spaces", extra_env={
        "SLURM_JOB_ID": "456", "SLURM_CPUS_PER_TASK": "6",
        "PROBE_CAPTURE": _shell_path(capture), "PROBE_STATUS": str(exit_code),
        "PYTHONHOME": "wrong-python", "PYTHONPATH": "wrong-packages",
    })
    assert result.returncode == exit_code, result.stderr
    values = _recorded(capture)
    assert values[0] == _shell_path(project)
    assert values[1].startswith(_shell_path(project / ".tmp" / "slurm-456."))
    assert values[2:6] == ["6"] * 4
    assert values[6:8] == ["unset", "unset"]
    assert values[8:] == ["driver path.py", "argument with spaces"]
    assert not list((project / ".tmp").iterdir())


def test_submission_rejects_project_outside_configured_scratch(cluster):
    project, _, capture, run = cluster
    result = run("submit.sh", "--account", "test-account", extra_env={
        "SAVIO_SCRATCH_ROOT": _shell_path(project / "different scratch"),
    })
    assert result.returncode != 0
    assert "scratch" in result.stderr.lower()
    assert not capture.exists()


def test_allocated_job_refuses_an_environment_from_incomplete_setup(cluster, tmp_path, posix_locks):
    project, _, _, run = cluster
    capture = tmp_path / "unexpected-python-execution"
    _write_script(project / ".savio" / "env" / "bin" / "python", '''
printf 'unexpected execution\\n' > "$PROBE_CAPTURE"
''')
    result = run("job.sh", "python", "driver.py", extra_env={
        "SLURM_JOB_ID": "789", "PROBE_CAPTURE": _shell_path(capture),
    })
    assert result.returncode != 0
    assert "setup" in result.stderr.lower()
    assert not capture.exists()


@pytest.mark.parametrize("verify_status", [0, 31])
def test_setup_marks_environment_ready_only_after_successful_verification(cluster, tmp_path, verify_status, posix_locks):
    project, commands, _, run = cluster
    prefix = project / ".savio" / "env"
    capture = tmp_path / "setup-python-args"
    env = _mock_python(prefix / "bin", capture)
    (prefix / "conda-meta").mkdir()
    (prefix / "conda-meta" / "history").write_text("mock existing environment\n", encoding="utf-8")
    marker = prefix / ".savio-ready"
    marker.write_text("previous successful setup\n", encoding="utf-8")
    _write_script(commands / "conda", '''
if [[ "${1:-}" == info ]]; then
    printf '%s\\n' "$TEST_CONDA_BASE"
fi
''')
    result = run("setup.sh", extra_env=env | {
        "SLURM_JOB_ID": "901", "SAVIO_CONDA_EXE": _shell_path(commands / "conda"),
        "SAVIO_SKIP_DATASET": "1", "TEST_CONDA_BASE": _shell_path(project / "unused-conda-base"),
        "PREFLIGHT_STATUS": str(verify_status),
    })
    assert result.returncode == verify_status, result.stderr
    assert marker.exists() == (verify_status == 0)
    calls = _python_calls(capture)
    assert any(call[0].endswith("verify_runtime.py") for call in calls)
    assert not list((project / ".tmp").iterdir())


def test_setup_cannot_modify_environment_while_a_run_holds_its_read_lock(cluster, posix_locks):
    if os.name != "posix":
        pytest.skip("fcntl interoperability requires a Linux test process")
    import fcntl

    project, _, _, run = cluster
    prefix = project / ".savio" / "env"
    prefix.mkdir(parents=True)
    marker = prefix / ".savio-ready"
    marker.write_text("in-use environment\n", encoding="utf-8")
    with Path(f"{prefix}.lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        result = run("setup.sh", extra_env={"SLURM_JOB_ID": "902"})
    assert result.returncode != 0
    assert marker.read_text(encoding="utf-8") == "in-use environment\n"
    assert "lock" in result.stderr.lower() or "in use" in result.stderr.lower()
