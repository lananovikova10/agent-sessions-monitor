#!/bin/zsh
# Run the improvement loop once (the same thing launchd runs every 8 hours).
# Usage: ./run-loop.sh [--dry-run] [--only LAN-5]
set -euo pipefail
cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
PY="$(command -v python3)"
exec "$PY" -I loop/orchestrator.py "$@"
