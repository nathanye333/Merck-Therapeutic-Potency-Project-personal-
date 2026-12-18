#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=environment.sh
source "${SCRIPT_DIR}/environment.sh"

usage() {
    cat <<'EOF'
Usage: bash scripts/savio/submit.sh [scheduler options] [-- command arg ...]
  --account NAME       Required (or SAVIO_ACCOUNT)
  --partition NAME     Default: savio3_htc (or SAVIO_PARTITION)
  --qos NAME           Optional (or SAVIO_QOS)
  --cpus N             Default: 4 (or SAVIO_CPUS)
  --time LIMIT         Default: 24:00:00 (or SAVIO_TIME)
  --mem SIZE           Optional (or SAVIO_MEM)
  --name NAME          Default: merck (or SAVIO_JOB_NAME); --job-name is an alias
  --dependency SPEC    Optional Slurm dependency, e.g. afterok:12345
  -h, --help           Show help
No command submits the lightweight install verifier. Models, credentials and
experiment inputs are checked by submit_rounds.sh/rounds.sh when running rounds.
EOF
}

ACCOUNT="${SAVIO_ACCOUNT:-}"
PARTITION="${SAVIO_PARTITION:-savio3_htc}"
QOS="${SAVIO_QOS:-}"
CPUS="${SAVIO_CPUS:-4}"
TIME_LIMIT="${SAVIO_TIME:-24:00:00}"
MEMORY="${SAVIO_MEM:-}"
JOB_NAME="${SAVIO_JOB_NAME:-merck}"
DEPENDENCY="${SAVIO_DEPENDENCY:-}"
while [[ "$#" -gt 0 ]]; do
    case "$1" in
        --account) ACCOUNT="${2:?missing --account value}"; shift 2 ;;
        --partition) PARTITION="${2:?missing --partition value}"; shift 2 ;;
        --qos) QOS="${2:?missing --qos value}"; shift 2 ;;
        --cpus) CPUS="${2:?missing --cpus value}"; shift 2 ;;
        --time) TIME_LIMIT="${2:?missing --time value}"; shift 2 ;;
        --mem) MEMORY="${2:?missing --mem value}"; shift 2 ;;
        --name|--job-name) JOB_NAME="${2:?missing --name value}"; shift 2 ;;
        --dependency) DEPENDENCY="${2:?missing --dependency value}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        --) shift; break ;;
        *) printf 'error: unknown scheduler option %s; put command after --\n' "$1" >&2; exit 2 ;;
    esac
done
if [[ -z "${ACCOUNT}" || -z "${PARTITION}" ]]; then
    printf 'error: set SAVIO_ACCOUNT or pass --account; choose account/partition/QoS from your Savio associations\n' >&2
    exit 2
fi
if [[ ! "${CPUS}" =~ ^[1-9][0-9]*$ ]]; then
    printf 'error: --cpus must be a positive integer\n' >&2
    exit 2
fi
if ! command -v sbatch >/dev/null 2>&1; then
    printf 'error: sbatch is unavailable; run this on a Savio login node\n' >&2
    exit 2
fi
PROJECT_ROOT="$(savio_project_root)"
savio_require_scratch "${PROJECT_ROOT}"
LOG_DIR="${PROJECT_ROOT}/.savio/logs"
mkdir -p -- "${LOG_DIR}"
# --export=ALL preserves the user's optional SAVIO_* settings without placing
# credentials or comma-containing paths in an sbatch option string.
export SAVIO_PROJECT_ROOT="${PROJECT_ROOT}"
export SAVIO_ENV_PREFIX="${SAVIO_ENV_PREFIX:-${PROJECT_ROOT}/.savio/env}"
SBATCH_ARGS=(--parsable "--account=${ACCOUNT}" "--partition=${PARTITION}"
    "--nodes=1" "--ntasks=1" "--cpus-per-task=${CPUS}" "--time=${TIME_LIMIT}"
    "--job-name=${JOB_NAME}" "--chdir=${PROJECT_ROOT}"
    "--output=${LOG_DIR}/%x-%j.out" --export=ALL)
[[ -z "${QOS}" ]] || SBATCH_ARGS+=("--qos=${QOS}")
[[ -z "${MEMORY}" ]] || SBATCH_ARGS+=("--mem=${MEMORY}")
[[ -z "${DEPENDENCY}" ]] || SBATCH_ARGS+=("--dependency=${DEPENDENCY}")
JOB_ID="$(sbatch "${SBATCH_ARGS[@]}" "${SCRIPT_DIR}/job.sh" "$@")"
JOB_ID="${JOB_ID%%;*}"
printf 'Submitted job %s\n' "${JOB_ID}"
printf 'Log: %s/%s-%s.out\n' "${LOG_DIR}" "${JOB_NAME}" "${JOB_ID}"
