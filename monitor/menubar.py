"""SwiftBar plugin output for Agent Flight Control Center.

Run by the SwiftBar wrapper in menubar/ every minute. Re-reads session states live (no AI, read-only,
under a second) and pairs them with the advice cached by the last hourly sweep.

  menubar.py               print the SwiftBar menu
  menubar.py --copy KEY    copy that session's resume command to the clipboard
  menubar.py --sweep       start a full sweep with advice in the background
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
import tomllib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect  # noqa: E402
import render  # noqa: E402
import sources  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.path.join(ROOT, "state")
DASHBOARD = os.path.join(ROOT, "dashboard", "index.html")
PY = sys.executable

SYMBOL = {
    "blocked": "hand.raised.fill", "question": "questionmark.bubble.fill", "ready": "checkmark.seal.fill",
    "stalled": "exclamationmark.triangle.fill", "your_turn": "arrowshape.turn.up.left.fill", "working": "airplane",
    "dormant": "parkingsign.circle", "ended": "airplane.arrival", "not_found": "antenna.radiowaves.left.and.right.slash",
}
COLOR = {"blocked": "#d84a43", "question": "#e8912d", "ready": "#3d9c5e", "stalled": "#cfa628", "your_turn": "#4277cc"}
WRAP = 64


def _load(path: str, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return default


def clean(text: str) -> str:
    """SwiftBar splits on '|' and reads lines; keep text on one line without pipes or backticks."""
    return str(text).replace("|", "│").replace("`", "").replace("\r", " ").replace("\n", " ").rstrip()


def ago(ts: float | None, now: float) -> str:
    if not ts:
        return "no activity"
    m = (now - ts) / 60
    if m < 1:
        return "just now"
    if m < 60:
        return f"{int(m)} min ago"
    if m < 48 * 60:
        return f"{round(m / 60)} h ago"
    return f"{round(m / 1440)} days ago"


def snapshot() -> tuple[list[dict], dict, dict]:
    """Live sessions (Air taken from the last sweep, since it needs the network) + cached advice + last sweep."""
    with open(os.path.join(ROOT, "sessions.toml"), "rb") as fh:
        cfg = tomllib.load(fh)
    latest = _load(os.path.join(STATE_DIR, "latest.json"), {})
    d = dict(cfg.get("discover", {}))
    d["sources"] = [x for x in d.get("sources", list(sources.ALL_SOURCES)) if x != "air"]
    entries, _ = sources.discover(dict(cfg, discover=d))
    live = collect.collect(entries, d.get("exclude_prompts"))
    live += [s for s in latest.get("sessions", []) if s.get("kind") == "air"]
    seen = _load(os.path.join(STATE_DIR, "seen.json"), {})
    for s in live:
        first = seen.get(s["key"])
        s["is_new"] = first is None or (bool(first) and time.time() - first < 5400)
    advice = _load(os.path.join(STATE_DIR, "advice.json"), {})
    return live, advice, latest


def line(text: str, **params) -> str:
    def fmt(k, v):
        v = str(v)
        return f'{k}="{v.replace(chr(34), chr(39))}"' if any(c in v for c in ' "=') else f"{k}={v}"
    p = " ".join(fmt(k, v) for k, v in params.items() if v is not None)
    return f"{clean(text)} | {p}" if p else clean(text)


def wrapped(prefix: str, text: str, indent: str = "--", **params) -> list[str]:
    parts = textwrap.wrap(" ".join(clean(text).split()), WRAP - len(prefix)) or [""]
    out = [line(f"{prefix}{parts[0]}", **params)]
    out += [line(" " * len(prefix) + p, trim="false", **params) for p in parts[1:]]
    return [indent + x for x in out]


def menu() -> str:
    now = time.time()
    try:
        sessions, advice, latest = snapshot()
    except Exception as exc:  # never leave the menu bar blank
        return "\n".join([line("✈ !", color="#d84a43"), "---", line(f"Monitor error: {exc}"),
                          line("Open dashboard", href=f"file://{DASHBOARD}")])
    waiting = [s for s in sessions if render.needs_you(s, advice.get(s["key"], {}))]
    urgent = [s for s in waiting if advice.get(s["key"], {}).get("urgency") == "now" or s["state"] in ("blocked", "question")]

    out = [line(str(len(waiting)), sfimage="airplane", color=COLOR["blocked"] if urgent else None,
                tooltip=f"{len(waiting)} sessions waiting on you"), "---"]
    out.append(line(f"Agent Flight Control Center · {len(waiting)} of {len(sessions)} waiting on you", size=13))
    sweep = latest.get("checked_at")
    out.append(line(f"Status live · advice from sweep {time.strftime('%a %H:%M', time.localtime(sweep)) if sweep else 'never'}",
                    color="gray", size=11))
    for n in latest.get("notices") or []:
        out.append(line(f"NOTAM: {n}", color="#cfa628", size=11, length=80))
    out.append("---")

    by_state: dict[str, list[dict]] = {}
    for s in sessions:
        by_state.setdefault(s["state"], []).append(s)
    for state in sorted(by_state, key=lambda k: collect.STATE_ORDER.get(k, 99)):
        group = sorted(by_state[state], key=lambda s: -(s.get("last_activity_ts") or 0))
        out.append(line(f"{render.STATE_LABEL.get(state, (state,))[0].upper()} · {len(group)}", size=11, color="gray"))
        for s in group:
            a = advice.get(s["key"], {})
            fresh = a.get("fingerprint") == s.get("fingerprint")
            mine = render.needs_you(s, a)
            title = f"{s['name']}  ·  {ago(s.get('last_activity_ts'), now)}" + ("  · NEW" if s.get("is_new") else "")
            out.append(line(title, sfimage=SYMBOL.get(state, "circle"), color=COLOR.get(state) if mine else None,
                            href=f"file://{DASHBOARD}", tooltip=clean(a.get("headline") or s.get("reason") or "")))
            needed = a.get("needed_from_you") if fresh else None
            if not needed:
                needed = (a.get("headline") if fresh and mine else None) or (s.get("reason") if mine else "Nothing right now")
            out += wrapped("Needed from you: ", needed, color=None if mine else "gray", size=12)
            steps = a.get("next_steps") or []
            if steps:
                out += wrapped("Next step: ", steps[0], size=12)
                for st in steps[1:]:
                    out += wrapped("Then: ", st, color="gray", size=12)
            if a and not fresh:
                out.append(line("--Advice is from before the latest activity; the next sweep refreshes it.", color="gray", size=11))
            stamp = time.strftime("%a %d %b %H:%M", time.localtime(s["last_activity_ts"])) if s.get("last_activity_ts") else "—"
            out.append(line(f"--Last activity: {ago(s.get('last_activity_ts'), now)} ({stamp})", size=12))
            project = os.path.basename((s.get("cwd") or "").rstrip("/")) or "—"
            out.append(line(f"--{s.get('app') or s['kind']} · {project}", color="gray", size=11))
            for p in (s.get("pr_links") or [])[-3:]:
                out.append(line(f"--Open PR #{p.get('number')} ({p.get('repo')})", href=p["url"], sfimage="arrow.up.right.square"))
            if s.get("resume_cmd"):
                out.append(line("--Copy resume command", bash=PY, param1="-I", param2=os.path.abspath(__file__),
                                param3="--copy", param4=s["key"], terminal="false", sfimage="doc.on.doc"))
    out += ["---",
            line("Open Agent Flight Control Center", href=f"file://{DASHBOARD}", sfimage="rectangle.grid.1x2"),
            line("Run a full sweep with advice now", bash=PY, param1="-I", param2=os.path.abspath(__file__),
                 param3="--sweep", terminal="false", refresh="true", sfimage="dot.radiowaves.left.and.right"),
            line("Refresh", refresh="true", sfimage="arrow.clockwise")]
    return "\n".join(out)


def copy(key: str) -> None:
    latest = _load(os.path.join(STATE_DIR, "latest.json"), {})
    cmd = next((s.get("resume_cmd") for s in latest.get("sessions", []) if s["key"] == key), None)
    if cmd is None:
        sessions, _, _ = snapshot()
        cmd = next((s.get("resume_cmd") for s in sessions if s["key"] == key), None)
    if cmd:
        subprocess.run(["pbcopy"], input=cmd, text=True)


def sweep() -> None:
    log = open(os.path.join(ROOT, "logs", "monitor.log"), "a")
    subprocess.Popen(["/bin/zsh", os.path.join(ROOT, "run.sh")], stdout=log, stderr=log, start_new_session=True)


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--copy":
        copy(sys.argv[2])
    elif len(sys.argv) > 1 and sys.argv[1] == "--sweep":
        sweep()
    else:
        print(menu())
