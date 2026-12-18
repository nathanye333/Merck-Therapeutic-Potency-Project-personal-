#!/usr/bin/env bash
# Shared helpers for the Savio batch entry points. Source this file.

savio_project_root() {
    local script_dir
    script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
    (cd -- "${SAVIO_PROJECT_ROOT:-${script_dir}/../..}" && pwd -P)
}

savio_resolve_path() {
    if realpath -m -- . >/dev/null 2>&1; then
        realpath -m -- "$1"
    else
        python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve())' "$1"
    fi
}

savio_scratch_root() {
    savio_resolve_path "${SAVIO_SCRATCH_ROOT:-/global/scratch/users/${USER:?USER is not set}}"
}

savio_require_scratch() {
    local target scratch
    target="$(savio_resolve_path "$1")" || return 2
    scratch="$(savio_scratch_root)" || return 2
    case "${target}/" in
        "${scratch}/"*) ;;
        *) printf 'error: %s must be under scratch %s\n' "${target}" "${scratch}" >&2; return 2 ;;
    esac
}

savio_configure_storage() {
    local project_root="$1"
    export SAVIO_ENV_PREFIX="${SAVIO_ENV_PREFIX:-${project_root}/.savio/env}"
    export SAVIO_CACHE_DIR="${SAVIO_CACHE_DIR:-${project_root}/.savio/cache}"
    savio_require_scratch "${SAVIO_ENV_PREFIX}"
    savio_require_scratch "${SAVIO_CACHE_DIR}"
    export PYTHONNOUSERSITE=1
    unset PYTHONHOME PYTHONPATH PIP_REQUIRE_VIRTUALENV
    export XDG_CACHE_HOME="${SAVIO_CACHE_DIR}"
    export PIP_CACHE_DIR="${SAVIO_CACHE_DIR}/pip"
    export CONDA_PKGS_DIRS="${SAVIO_CACHE_DIR}/conda/pkgs"
    export CONDA_ENVS_PATH="${project_root}/.savio/envs"
    export TORCH_HOME="${SAVIO_CACHE_DIR}/torch"
    export MPLCONFIGDIR="${SAVIO_CACHE_DIR}/matplotlib"
    export NUMBA_CACHE_DIR="${SAVIO_CACHE_DIR}/numba"
    export PIP_NO_INPUT=1
    export PIP_DEFAULT_TIMEOUT="${PIP_DEFAULT_TIMEOUT:-120}"
    export PIP_RETRIES="${PIP_RETRIES:-20}"
    mkdir -p -- "${PIP_CACHE_DIR}" "${CONDA_PKGS_DIRS}" "${TORCH_HOME}" \
        "${MPLCONFIGDIR}" "${NUMBA_CACHE_DIR}" "${project_root}/.tmp" \
        "${project_root}/.savio/logs"
}

savio_lock_env() {
    local mode="$1"
    mkdir -p -- "$(dirname -- "${SAVIO_ENV_PREFIX}")"
    exec 9>"${SAVIO_ENV_PREFIX}.lock"
    if ! flock "${mode}" -n 9; then
        printf 'error: environment is in use by another setup/runtime job: %s\n' "${SAVIO_ENV_PREFIX}" >&2
        return 2
    fi
}

savio_load_conda() {
    if [[ -n "${SAVIO_CONDA_EXE:-}" ]]; then
        if [[ ! -x "${SAVIO_CONDA_EXE}" ]]; then
            printf 'error: SAVIO_CONDA_EXE is not executable: %s\n' "${SAVIO_CONDA_EXE}" >&2
            return 2
        fi
        return
    fi
    if ! type -P conda >/dev/null 2>&1; then
        if ! command -v module >/dev/null 2>&1; then
            if [[ -r /etc/profile.d/modules.sh ]]; then
                # shellcheck source=/dev/null
                source /etc/profile.d/modules.sh
            elif [[ -r /usr/share/lmod/lmod/init/bash ]]; then
                # shellcheck source=/dev/null
                source /usr/share/lmod/lmod/init/bash
            fi
        fi
        if ! command -v module >/dev/null 2>&1; then
            printf 'error: module is unavailable; initialize the Savio login environment or set SAVIO_CONDA_EXE\n' >&2
            return 2
        fi
        module load "${SAVIO_CONDA_MODULE:-anaconda3}"
    fi
    SAVIO_CONDA_EXE="$(type -P conda)"
    if [[ ! -x "${SAVIO_CONDA_EXE}" ]]; then
        printf 'error: no conda executable after loading the Savio module\n' >&2
        return 2
    fi
    export SAVIO_CONDA_EXE
}

savio_activate_env() {
    if [[ ! -x "${SAVIO_ENV_PREFIX}/bin/python" ]]; then
        printf 'error: missing %s/bin/python; submit setup first\n' "${SAVIO_ENV_PREFIX}" >&2
        return 2
    fi
    # Conda activation also applies any environment-specific activation scripts.
    if [[ -n "${SAVIO_CONDA_EXE:-}" && -x "${SAVIO_CONDA_EXE}" ]]; then
        local conda_base
        conda_base="$("${SAVIO_CONDA_EXE}" info --base)"
        if [[ -r "${conda_base}/etc/profile.d/conda.sh" ]]; then
            # shellcheck source=/dev/null
            source "${conda_base}/etc/profile.d/conda.sh"
            conda activate "${SAVIO_ENV_PREFIX}"
        fi
    fi
    export CONDA_PREFIX="${SAVIO_ENV_PREFIX}"
    export PATH="${SAVIO_ENV_PREFIX}/bin:${PATH}"
    hash -r
}

savio_init_job() {
    if [[ -z "${SLURM_JOB_ID:-}" ]]; then
        printf 'error: run through a Savio submission wrapper or sbatch\n' >&2
        return 2
    fi
    PROJECT_ROOT="$(savio_project_root)"
    savio_require_scratch "${PROJECT_ROOT}"
    cd -- "${PROJECT_ROOT}"
    savio_configure_storage "${PROJECT_ROOT}"
    JOB_TMP="$(mktemp -d "${PROJECT_ROOT}/.tmp/slurm-${SLURM_JOB_ID}.XXXXXX")"
    export TMPDIR="${JOB_TMP}"
    trap 'rm -rf -- "${JOB_TMP}"' EXIT
}
