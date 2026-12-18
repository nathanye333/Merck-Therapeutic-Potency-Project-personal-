#!/usr/bin/env bash
# Executed on a compute node by submit.sh; command arguments are preserved.
set -euo pipefail

if [[ -n "${SAVIO_PROJECT_ROOT:-}" ]]; then
    SCRIPT_DIR="${SAVIO_PROJECT_ROOT}/scripts/savio"
else
    SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
fi
# shellcheck source=environment.sh
source "${SCRIPT_DIR}/environment.sh"
savio_init_job
savio_lock_env --shared
if [[ ! -f "${SAVIO_ENV_PREFIX}/.savio-ready" ]]; then
    printf 'error: setup has not completed for %s; submit setup and inspect its log\n' "${SAVIO_ENV_PREFIX}" >&2
    exit 2
fi
savio_activate_env

THREADS="${SLURM_CPUS_PER_TASK:-1}"
export OMP_NUM_THREADS="${THREADS}"
export MKL_NUM_THREADS="${THREADS}"
export OPENBLAS_NUM_THREADS="${THREADS}"
export NUMEXPR_NUM_THREADS="${THREADS}"
export TOKENIZERS_PARALLELISM=false
export PYTHONUNBUFFERED=1
if [[ "$#" -eq 0 ]]; then
    set -- python scripts/savio/verify_runtime.py --mode install
fi
printf 'job=%s host=%s project=%s python=%s cpus=%s\n' \
    "${SLURM_JOB_ID}" "$(hostname)" "${PROJECT_ROOT}" "$(command -v python)" "${THREADS}"
"$@"
