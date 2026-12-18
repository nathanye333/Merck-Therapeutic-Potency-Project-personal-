#!/usr/bin/env bash
# Executed on a compute node by submit_setup.sh.
set -euo pipefail

if [[ -n "${SAVIO_PROJECT_ROOT:-}" ]]; then
    SCRIPT_DIR="${SAVIO_PROJECT_ROOT}/scripts/savio"
else
    SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
fi
# shellcheck source=environment.sh
source "${SCRIPT_DIR}/environment.sh"
savio_init_job

savio_lock_env --exclusive
# A failed retry must not leave a success marker from an older installation.
rm -f -- "${SAVIO_ENV_PREFIX}/.savio-ready"

printf '[1/5] Preparing the Python 3.12 environment at %s\n' "${SAVIO_ENV_PREFIX}"
if [[ ! -x "${SAVIO_ENV_PREFIX}/bin/python" ]]; then
    if [[ -e "${SAVIO_ENV_PREFIX}" ]]; then
        printf 'error: incomplete environment at %s; move it aside or select a fresh SAVIO_ENV_PREFIX, then resubmit\n' \
            "${SAVIO_ENV_PREFIX}" >&2
        exit 2
    fi
    savio_load_conda
    "${SAVIO_CONDA_EXE}" create --yes --prefix "${SAVIO_ENV_PREFIX}" \
        --override-channels --channel conda-forge python=3.12 pip
fi
# Never let Conda resolve an existing pip-populated environment on a retry.
savio_activate_env
python - <<'PY'
import sys
if sys.version_info[:2] != (3, 12):
    raise SystemExit(f"Savio requires Python 3.12, found {sys.version.split()[0]}")
PY

printf '[2/5] Installing the pinned project dependencies...\n'
python -m pip install --upgrade pip setuptools wheel
# Keep the exact Torch package used by the model bundles. Substituting +cpu
# wheels changes torch.__version__ and fails the unchanged pIC50 manifest check.
python -m pip install --prefer-binary --upgrade-strategy only-if-needed \
    -r "${PROJECT_ROOT}/requirements.txt"
python - <<'PY'
import os
from pathlib import Path
import sys
import openbabel

# Some wheels keep the CLI beside the extension; DOCKSTRING requires it on PATH.
destination = Path(sys.executable).parent / "obabel"
if not destination.exists():
    bundled = Path(openbabel.__file__).resolve().parent / "bin" / "obabel"
    if not bundled.is_file() or not os.access(bundled, os.X_OK):
        raise SystemExit(f"Open Babel CLI is missing or not executable: {bundled}")
    if destination.is_symlink():
        destination.unlink()
    destination.symlink_to(bundled)
PY

printf '[3/5] Checking dependency resolution...\n'
python -m pip check
printf '[4/5] Preparing the DOCKSTRING novelty-reference dataset...\n'
if [[ "${SAVIO_SKIP_DATASET:-0}" == 1 ]]; then
    printf 'Dataset preparation skipped by SAVIO_SKIP_DATASET=1.\n'
else
    DATASET_ARGS=(--output "${PROJECT_ROOT}/data/dockstring-dataset.tsv" --target F2 --with-clusters)
    if [[ -n "${SAVIO_DATASET_SOURCE:-}" ]]; then
        DATASET_ARGS+=(--source "${SAVIO_DATASET_SOURCE}")
    fi
    if [[ -n "${SAVIO_CLUSTER_SOURCE:-}" ]]; then
        DATASET_ARGS+=(--cluster-source "${SAVIO_CLUSTER_SOURCE}")
    fi
    python "${PROJECT_ROOT}/scripts/prepare_dockstring_dataset.py" "${DATASET_ARGS[@]}"
fi
printf '[5/5] Checking the installed runtime (models and credentials are optional)...\n'
python scripts/savio/verify_runtime.py --mode install
python -m pip freeze --all >"${PROJECT_ROOT}/.savio/logs/pip-freeze-${SLURM_JOB_ID}.txt"
printf 'setup_job=%s\npython=3.12\n' "${SLURM_JOB_ID}" >"${SAVIO_ENV_PREFIX}/.savio-ready.tmp"
mv -- "${SAVIO_ENV_PREFIX}/.savio-ready.tmp" "${SAVIO_ENV_PREFIX}/.savio-ready"
printf '\nSavio setup complete: %s\n' "${SAVIO_ENV_PREFIX}"
