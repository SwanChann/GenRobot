#!/usr/bin/env bash
set -eu
project_dir=$(cd -- "$(dirname -- "$0")" && pwd)
exec "$project_dir/.venv/bin/python" "$project_dir/pipeline/finger_trajectory.py" "$@"
