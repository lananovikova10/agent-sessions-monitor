#!/bin/zsh
# <xbar.title>Agent Flight Control Center</xbar.title>
# <xbar.desc>Coding-agent sessions waiting on you, with what's needed and the next step.</xbar.desc>
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
# <swiftbar.refreshOnOpen>true</swiftbar.refreshOnOpen>
# SwiftBar runs this every minute (the ".1m" in the name). The monitor lives at AFCC_ROOT.
AFCC_ROOT="__AFCC_ROOT__"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
export AFCC_MENUBAR=1  # lets the menu start advice jobs; direct runs of menubar.py don't
exec /opt/homebrew/bin/python3 -I "$AFCC_ROOT/monitor/menubar.py"
