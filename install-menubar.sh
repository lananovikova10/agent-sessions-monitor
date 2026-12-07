#!/bin/zsh
# Install SwiftBar (if needed) and connect the Agent Flight Control Center menu bar plugin.
# Uninstall the plugin: ./install-menubar.sh --uninstall
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$PWD"
DEFAULT_DIR="$HOME/Library/Application Support/SwiftBar/Plugins"
PLUGIN_DIR="$(defaults read com.ameba.SwiftBar PluginDirectory 2>/dev/null || true)"
PLUGIN_DIR="${PLUGIN_DIR:-$DEFAULT_DIR}"
PLUGIN="$PLUGIN_DIR/afcc.1m.sh"

if [[ "${1:-}" == "--uninstall" ]]; then
  rm -f "$PLUGIN"; open -g "swiftbar://refreshallplugins" 2>/dev/null || true
  echo "Removed $PLUGIN"; exit 0
fi

if ! [[ -d /Applications/SwiftBar.app || -d "$HOME/Applications/SwiftBar.app" ]]; then
  echo "Installing SwiftBar with Homebrew…"
  brew install --cask swiftbar
fi

mkdir -p "$PLUGIN_DIR"
defaults write com.ameba.SwiftBar PluginDirectory -string "$PLUGIN_DIR"
sed "s|__AFCC_ROOT__|$ROOT|" menubar/afcc.1m.sh > "$PLUGIN"
chmod +x "$PLUGIN"

if pgrep -xq SwiftBar; then
  open -g "swiftbar://refreshallplugins"
else
  open /Applications/SwiftBar.app 2>/dev/null || open -a SwiftBar
fi
echo "Plugin installed: $PLUGIN"
echo "Look for the airplane icon in the menu bar."
