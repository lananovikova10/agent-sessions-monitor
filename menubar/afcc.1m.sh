#!/bin/zsh
# <xbar.title>Agent Flight Control Center</xbar.title>
# <xbar.desc>Coding-agent sessions waiting on you, with what's needed and the next step.</xbar.desc>
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
# <swiftbar.refreshOnOpen>true</swiftbar.refreshOnOpen>
# SwiftBar runs this every minute (the ".1m" in the name). The monitor lives at AFCC_ROOT.
AFCC_ROOT="__AFCC_ROOT__"
export PATH="$HOME/.local/bin:$HOME/.pyenv/shims:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
export AFCC_MENUBAR=1  # lets the menu start advice jobs; direct runs of menubar.py don't
source "$AFCC_ROOT/monitor/find_python.sh"
if ! PY="$(afcc_python 2>/dev/null)"; then
  echo "! | sfimage=airplane color=#d84a43"
  echo "---"
  echo "No Python 3.11 or newer found"
  echo "Run ./afcc doctor in $AFCC_ROOT | font=Menlo"
  exit 0
fi
exec "$PY" -I "$AFCC_ROOT/monitor/menubar.py"
