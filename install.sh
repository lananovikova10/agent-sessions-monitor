#!/bin/zsh
# Install (or reinstall) the launchd job on the [schedule] in sessions.toml (default: hourly 09:00-20:00, Monday-Friday).
# Run it again after changing the schedule. Uninstall: ./install.sh --uninstall
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$PWD"
export PATH="$HOME/.local/bin:$HOME/.pyenv/shims:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
source monitor/find_python.sh
LABEL="com.$(id -un | tr 'A-Z' 'a-z' | tr -c 'a-z0-9\n' '-').agent-sessions-monitor"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

if [[ "${1:-}" == "--uninstall" ]]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"; echo "Removed $LABEL"; exit 0
fi

# Both stop here, with the reason, before the old job is touched: no Python 3.11+, or a wrong [schedule].
PY="$(afcc_python)"
CALENDAR="$("$PY" -I monitor/schedule.py --launchd)"
WHEN="$("$PY" -I monitor/schedule.py)"
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
mkdir -p "$ROOT/logs" "$HOME/Library/LaunchAgents"
{
  cat <<XML
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/bin/zsh</string><string>$ROOT/run.sh</string></array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>StandardOutPath</key><string>$ROOT/logs/monitor.log</string>
  <key>StandardErrorPath</key><string>$ROOT/logs/monitor.err.log</string>
  <key>ProcessType</key><string>Background</string>
  <key>StartCalendarInterval</key>
  <array>
XML
  print -r -- "$CALENDAR"
  cat <<XML
  </array>
</dict>
</plist>
XML
} > "$PLIST"
plutil -lint "$PLIST" >/dev/null
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "Installed $LABEL -> $PLIST"
echo "Runs $WHEN, with $PY. Dashboard: $ROOT/dashboard/index.html"
echo "Check the setup any time with ./afcc doctor"
