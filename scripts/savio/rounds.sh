#!/usr/bin/env bash
# Called inside job.sh's activated environment; never source a credentials file.
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
driver_args=("$@")
config='configs/team-planner-critic.json'
seeds=''
has_config=0
has_env=0
for ((index=0; index<${#driver_args[@]}; index++)); do
    case ${driver_args[index]} in
        --config)
            config=${driver_args[index+1]:?--config requires a path}
            has_config=1 ;;
        --config=*) config=${driver_args[index]#*=}; has_config=1 ;;
        --env-file|--env-file=*) has_env=1 ;;
        --seeds-file) seeds=${driver_args[index+1]:?--seeds-file requires a path} ;;
        --seeds-file=*) seeds=${driver_args[index]#*=} ;;
        --help|-h) exec python "$script_dir/../run_rounds.py" --help ;;
    esac
done
if (( ! has_config )); then driver_args+=(--config "$config"); fi
if (( ! has_env )); then driver_args+=(--env-file .env); fi
preflight_args=(--mode inputs --config "$config")
if [[ -n $seeds ]]; then preflight_args+=(--seeds-file "$seeds"); fi
python "$script_dir/verify_runtime.py" "${preflight_args[@]}"
exec python "$script_dir/../run_rounds.py" "${driver_args[@]}"
