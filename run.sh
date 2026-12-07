#!/bin/zsh
# Run one monitor check now (the same thing launchd runs hourly).
# Usage: ./run.sh [--no-ai] [--force]
set -euo pipefail
cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
exec /opt/homebrew/bin/python3 -I monitor/run.py "$@"
