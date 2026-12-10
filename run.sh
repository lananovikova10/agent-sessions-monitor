#!/bin/zsh
# Run one monitor check now (the same thing launchd runs on the schedule in sessions.toml).
# Usage: ./run.sh [--no-ai] [--force]
set -euo pipefail
cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:$HOME/.pyenv/shims:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
source monitor/find_python.sh
PY="$(afcc_python)"
exec "$PY" -I monitor/run.py "$@"
