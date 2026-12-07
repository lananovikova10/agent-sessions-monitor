"""Optional Claude Code hooks: tell the monitor when a session waits for permission or finishes a turn.

Claude Code runs `hooks.py record` on its Notification and Stop hooks and passes the event as JSON on stdin.
The hook stores the latest event of each kind in state/hooks/<session id>.json; the collector trusts an
event while the session's transcript has nothing newer, and falls back to its heuristics otherwise.

  hooks.py install      add the hooks to ~/.claude/settings.json (opt-in; changes no session)
  hooks.py uninstall    remove them again
  hooks.py record       called by Claude Code; never prints, always exits 0
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS_DIR = os.path.join(ROOT, "state", "hooks")
SETTINGS = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
EVENTS = ("Notification", "Stop")
SCRIPT = os.path.abspath(__file__)


def _event_path(session_id: str, hooks_dir: str = HOOKS_DIR) -> str | None:
    if not session_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
        return None
    return os.path.join(hooks_dir, f"{session_id}.json")


def event_kind(payload: dict) -> str | None:
    """permission / asking / idle / stop, or None for events the monitor doesn't use."""
    name = payload.get("hook_event_name")
    if name == "Stop":
        return "stop"
    if name != "Notification":
        return None
    ntype = payload.get("notification_type") or ""
    message = str(payload.get("message") or "").lower()
    if ntype == "permission_prompt" or (not ntype and "permission" in message):
        return "permission"
    if ntype == "elicitation_dialog":
        return "asking"
    if ntype == "idle_prompt" or (not ntype and "waiting for your input" in message):
        return "idle"
    return None


def record(payload: dict, hooks_dir: str = HOOKS_DIR, now: float | None = None) -> bool:
    """Store the event under its kind, keeping the other kinds. Returns True when something was written."""
    kind = event_kind(payload)
    path = _event_path(str(payload.get("session_id") or ""), hooks_dir)
    if not kind or not path:
        return False
    os.makedirs(hooks_dir, exist_ok=True)
    events = read_events(payload["session_id"], hooks_dir)
    events[kind] = {"ts": time.time() if now is None else now, "message": str(payload.get("message") or "")[:200]}
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(events, fh)
    os.replace(tmp, path)
    return True


def read_events(session_id: str | None, hooks_dir: str = HOOKS_DIR) -> dict:
    """{kind: {"ts", "message"}} for a session; empty when the hooks aren't installed or never fired."""
    path = _event_path(session_id or "", hooks_dir)
    if not path:
        return {}
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("ts"), (int, float))} \
        if isinstance(data, dict) else {}


# --------------------------------------------------------------------------- settings.json

def command() -> str:
    return f"{shlex.quote(sys.executable)} -I {shlex.quote(SCRIPT)} record"


def _is_ours(hook: dict) -> bool:
    return isinstance(hook, dict) and "monitor/hooks.py" in str(hook.get("command", "")) \
        and str(hook.get("command", "")).endswith(" record")


def without_ours(settings: dict) -> dict:
    """Settings with every AFCC hook removed; everything else is kept as it was."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return dict(settings)
    cleaned = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            cleaned[event] = groups
            continue
        kept = []
        for g in groups:
            if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                inner = [h for h in g["hooks"] if not _is_ours(h)]
                if not inner:
                    continue
                g = dict(g, hooks=inner)
            kept.append(g)
        if kept:
            cleaned[event] = kept
    out = dict(settings)
    if cleaned:
        out["hooks"] = cleaned
    else:
        out.pop("hooks", None)
    return out


def with_ours(settings: dict, cmd: str) -> dict:
    out = without_ours(settings)
    hooks = dict(out.get("hooks") or {})
    for event in EVENTS:
        hooks[event] = list(hooks.get(event) or []) + [{"hooks": [{"type": "command", "command": cmd, "timeout": 10}]}]
    out["hooks"] = hooks
    return out


def _edit_settings(change, path: str = SETTINGS) -> int:
    try:
        with open(path) as fh:
            text = fh.read()
    except FileNotFoundError:
        text = ""
    try:
        settings = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError as exc:
        print(f"{path} is not valid JSON ({exc}); left unchanged.", file=sys.stderr)
        return 1
    if not isinstance(settings, dict):
        print(f"{path} is not a JSON object; left unchanged.", file=sys.stderr)
        return 1
    new = change(settings)
    if new == settings:
        print(f"{path} already up to date.")
        return 0
    real = os.path.realpath(path)  # edit a symlink's target, so dotfile setups keep their link
    os.makedirs(os.path.dirname(real), exist_ok=True)
    backup = real + ".afcc-backup"
    if text and not os.path.exists(backup):  # keep the file from before the first change
        with open(backup, "w") as fh:
            fh.write(text)
    tmp = real + ".afcc-tmp"
    with open(tmp, "w") as fh:
        json.dump(new, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    if os.path.exists(real):
        shutil.copymode(real, tmp)
    os.replace(tmp, real)
    print(f"Updated {real}" + (f" (your file from before the first change is in {backup})."
                               if os.path.exists(backup) else "."))
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "record":
        try:
            record(json.load(sys.stdin))
        except Exception:  # a monitor problem must never get in the way of a session
            pass
        return 0
    if cmd == "install":
        rc = _edit_settings(lambda s: with_ours(s, command()))
        if rc == 0:
            print("Claude Code sessions now report permission prompts and finished turns to the monitor. "
                  "Sessions that were already running may need a restart to pick the hooks up.")
        return rc
    if cmd == "uninstall":
        return _edit_settings(without_ours)
    print(__doc__.strip())
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
