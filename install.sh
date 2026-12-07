#!/bin/zsh
# Install (or reinstall) the launchd job: hourly 09:00-20:00, Monday-Friday.
# Uninstall: ./install.sh --uninstall
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$PWD"
LABEL="com.$(id -un | tr 'A-Z' 'a-z' | tr -c 'a-z0-9\n' '-').agent-sessions-monitor"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
if [[ "${1:-}" == "--uninstall" ]]; then
  rm -f "$PLIST"; echo "Removed $LABEL"; exit 0
fi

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
  for wd in 1 2 3 4 5; do        # launchd: 1=Monday ... 5=Friday
    for h in {9..20}; do
      echo "    <dict><key>Weekday</key><integer>$wd</integer><key>Hour</key><integer>$h</integer><key>Minute</key><integer>0</integer></dict>"
    done
  done
  cat <<XML
  </array>
</dict>
</plist>
XML
} > "$PLIST"
plutil -lint "$PLIST" >/dev/null
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "Installed $LABEL -> $PLIST"
echo "Runs hourly 09:00-20:00 Mon-Fri. Dashboard: $ROOT/dashboard/index.html"
