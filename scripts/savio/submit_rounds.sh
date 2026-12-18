#!/usr/bin/env bash
# Slurm options precede --; all remaining options go unchanged to run_rounds.py.
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
slurm_args=()
while (($#)); do
    if [[ $1 == -- ]]; then shift; break; fi
    if [[ $1 == --help || $1 == -h ]]; then
        printf '%s\n' 'Usage: bash scripts/savio/submit_rounds.sh [Slurm options] -- [run_rounds.py options]' \
            'Slurm options: --account, --partition, --qos, --cpus, --mem, --time, --dependency, --job-name' \
            'Example: bash scripts/savio/submit_rounds.sh --account fc_PROJECT -- --rounds 10' \
            'Use -- --help for the original multi-round driver help.'
        exit 0
    fi
    slurm_args+=("$1")
    shift
done
exec bash "$script_dir/submit.sh" "${slurm_args[@]}" -- bash "$script_dir/rounds.sh" "$@"
