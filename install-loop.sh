#!/bin/zsh
# Install (or reinstall) the improvement loop's launchd job. It runs every `interval_hours` from loop/loop.toml.
# Uninstall: ./install-loop.sh --uninstall
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$PWD"
LABEL="com.$(id -un | tr 'A-Z' 'a-z' | tr -c 'a-z0-9\n' '-').agent-sessions-monitor.loop"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
if [[ "${1:-}" == "--uninstall" ]]; then
  rm -f "$PLIST"; echo "Removed $LABEL"; exit 0
fi

HOURS="$(/usr/bin/awk -F= '/^interval_hours/ {gsub(/[ \t]/, "", $2); print $2; exit}' loop/loop.toml)"
SECONDS_BETWEEN=$(( ${HOURS:-8} * 3600 ))
mkdir -p "$ROOT/logs" "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/bin/zsh</string><string>$ROOT/run-loop.sh</string></array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>StandardOutPath</key><string>$ROOT/logs/loop.out.log</string>
  <key>StandardErrorPath</key><string>$ROOT/logs/loop.err.log</string>
  <key>ProcessType</key><string>Background</string>
  <key>StartInterval</key><integer>$SECONDS_BETWEEN</integer>
</dict>
</plist>
XML
plutil -lint "$PLIST" >/dev/null
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "Installed $LABEL -> $PLIST"
echo "Runs every ${HOURS:-8} h. Log: $ROOT/logs/loop.log"
