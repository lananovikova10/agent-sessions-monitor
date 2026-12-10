# Sourced by run.sh, afcc, install.sh and the menu bar plugin (zsh). afcc_python prints the newest Python 3.11+
# it finds: AFCC_PYTHON if set, then PATH, Homebrew (Apple silicon and Intel), pyenv, uv and python.org installs.
# The newest wins because compressed Codex logs need Python 3.14. macOS's /usr/bin/python3 (3.9) is too old.
# Nothing found: says what to install on stderr and returns 1.
AFCC_MIN_PYTHON=311  # tomllib

afcc_python() {
  local c p v best="" best_v=0
  local -a seen
  for c in "${AFCC_PYTHON:-}" python3.14 python3.13 python3.12 python3.11 python3 \
      /opt/homebrew/bin/python3 /usr/local/bin/python3 "$HOME/.pyenv/shims/python3" "$HOME/.local/bin/python3" \
      "$HOME"/.pyenv/versions/*/bin/python3(N) "$HOME"/.local/share/uv/python/*/bin/python3(N) \
      /Library/Frameworks/Python.framework/Versions/*/bin/python3(N); do
    [[ -n "$c" ]] || continue
    p="$(command -v "$c" 2>/dev/null)" || continue
    [[ "$p" == /usr/bin/* || ${seen[(Ie)$p]} -gt 0 ]] && continue
    seen+=("$p")
    v="$("$p" -I -c 'import sys; print("%d%02d" % sys.version_info[:2])' 2>/dev/null)" || continue
    if (( v >= AFCC_MIN_PYTHON && v > best_v )); then best="$p"; best_v=$v; fi
    [[ -n "${AFCC_PYTHON:-}" && "$c" == "$AFCC_PYTHON" && -n "$best" ]] && break  # an explicit choice that works wins
  done
  if [[ -z "$best" ]]; then
    print -u2 "AFCC needs Python 3.11 or newer (3.14 to read compressed Codex logs) and found none."
    print -u2 "Install one: 'brew install python@3.14', 'pyenv install 3.14', or 'uv python install 3.14'."
    print -u2 "Or point AFCC_PYTHON at a python3 (3.11+) and run './afcc doctor' again."
    return 1
  fi
  print -r -- "$best"
}
