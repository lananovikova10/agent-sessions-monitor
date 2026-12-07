"""Made-up sessions that put every state on screen, for the bug hunter.

build() copies the monitor code to a temp folder, points HOME at a fake home with one session per state,
runs a sweep without AI, adds fake advice keyed to each session's fingerprint, and renders the dashboard and
menu bar output. Nothing reads or writes the real ~/.claude, ~/.codex or the live state/ folder.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time

ALIVE_PID = 1  # launchd: always running, and os.kill(1, 0) raises PermissionError, which the monitor counts as alive

# key -> (expected state, registry status or None for no registry entry, minutes since last activity, transcript)
SESSIONS = {
    "fx-blocked-ask": ("blocked", "busy", 2, "ask"),
    "fx-blocked-perm": ("blocked", "busy", 10, "perm"),
    "fx-question": ("question", "idle", 15, "question"),
    "fx-ready": ("ready", "idle", 20, "pr"),
    "fx-stalled": ("stalled", "busy", 50, "plain"),
    "fx-your-turn": ("your_turn", "idle", 5, "plain"),
    "fx-working": ("working", "busy", 1, "bash"),
    "fx-dormant": ("dormant", "idle", 3.5 * 1440, "plain"),
    "fx-ended": ("ended", None, 120, "plain"),
    "fx-no-transcript": ("not_found", "idle", 0, None),
    "fx-escaping": ("your_turn", "idle", 30, "markup"),
}
NAMES = {
    "fx-escaping": "<img src=x onerror=alert(1)> a very long session name that keeps going to test wrapping",
}


def _ts(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


def _transcript(kind: str, cwd: str, sid: str, at: float, title: str) -> list[dict]:
    base = {"cwd": cwd, "sessionId": sid, "entrypoint": "cli"}
    lines = [{"type": "ai-title", "aiTitle": title},
             {**base, "type": "user", "timestamp": _ts(at - 300), "message": {"content": "Please fix the demo bug"}}]
    say = lambda text, t=at: {**base, "type": "assistant", "timestamp": _ts(t),  # noqa: E731
                              "message": {"content": [{"type": "text", "text": text}]}}
    tool = lambda name, inp, t=at: {**base, "type": "assistant", "timestamp": _ts(t),  # noqa: E731
                                    "message": {"content": [{"type": "tool_use", "id": f"tu-{sid}", "name": name,
                                                             "input": inp}]}}
    if kind == "ask":
        lines += [say("I need one decision first.", at - 5),
                  tool("AskUserQuestion", {"questions": [{"question": "Which database should the demo use?"}]})]
    elif kind == "perm":
        lines += [tool("Edit", {"description": "Edit config/settings.yml"})]
    elif kind == "bash":
        lines += [tool("Bash", {"command": "make test", "description": "Run the test suite"})]
    elif kind == "question":
        lines += [say("I refactored the parser and the tests pass. Should I also update the docs?")]
    elif kind == "pr":
        lines += [say("Opened https://github.com/demo/demo-app/pull/42 with the fix."),
                  {"type": "pr-link", "prUrl": "https://github.com/demo/demo-app/pull/42", "prNumber": 42,
                   "prRepository": "demo/demo-app", "timestamp": _ts(at)}]
    elif kind == "markup":
        lines += [say("Done. I changed `render()` in <b>main.py</b> & updated https://example.com/docs?x=1&y=2.")]
    else:
        lines += [say("All tests pass and the change is committed.")]
    return lines


def make_home(home: str, now: float) -> dict[str, str]:
    """Write the fake home. Returns {fixture key: expected state}."""
    expected = {}
    for key, (state, status, minutes, kind) in SESSIONS.items():
        sid = f"00000000-0000-4000-8000-{int(hashlib.sha1(key.encode()).hexdigest(), 16) % 10**12:012d}"
        cwd = f"/tmp/afcc-fixtures/{key}"
        at = now - minutes * 60
        if status:
            os.makedirs(os.path.join(home, ".claude", "sessions"), exist_ok=True)
            with open(os.path.join(home, ".claude", "sessions", f"{key}.json"), "w") as fh:
                json.dump({"sessionId": sid, "pid": ALIVE_PID, "cwd": cwd, "status": status, "entrypoint": "cli",
                           "name": NAMES.get(key, key), "statusUpdatedAt": int(at * 1000)}, fh)
        if kind:
            proj = os.path.join(home, ".claude", "projects", re.sub(r"[^A-Za-z0-9]", "-", cwd))
            os.makedirs(proj, exist_ok=True)
            with open(os.path.join(proj, f"{sid}.jsonl"), "w") as fh:
                fh.write("\n".join(json.dumps(x) for x in _transcript(kind, cwd, sid, at, NAMES.get(key, key))) + "\n")
        expected[NAMES.get(key, key)] = state
    # One Codex thread whose turn finished.
    tid = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0001"
    day = time.strftime("%Y/%m/%d", time.localtime(now))
    roll = os.path.join(home, ".codex", "sessions", day, f"rollout-{_ts(now)[:19].replace(':', '-')}-{tid}.jsonl")
    os.makedirs(os.path.dirname(roll), exist_ok=True)
    with open(roll, "w") as fh:
        for x in ({"timestamp": _ts(now - 600), "type": "session_meta",
                   "payload": {"id": tid, "cwd": "/tmp/afcc-fixtures/codex-demo", "originator": "codex_cli_rs"}},
                  {"timestamp": _ts(now - 590), "type": "event_msg", "payload": {"type": "task_started"}},
                  {"timestamp": _ts(now - 480), "type": "event_msg",
                   "payload": {"type": "task_complete", "last_agent_message": "Finished the demo migration."}}):
            fh.write(json.dumps(x) + "\n")
    with open(os.path.join(home, ".codex", "session_index.jsonl"), "w") as fh:
        fh.write(json.dumps({"id": tid, "thread_name": "fx-codex-your-turn", "updated_at": _ts(now - 480)}) + "\n")
    expected["fx-codex-your-turn"] = "your_turn"
    return expected


def _advice(latest: dict) -> dict:
    """Fake advice matching each session's fingerprint, so strips show headlines, needs and next steps."""
    out = {}
    for s in latest.get("sessions", []):
        needs = s["state"] in ("blocked", "question", "ready", "stalled", "your_turn")
        out[s["key"]] = {"fingerprint": s["fingerprint"], "needs_you": needs, "generated_at": time.time(),
                         "urgency": "now" if s["state"] in ("blocked", "question") else "soon" if needs else "later",
                         "headline": f"Demo headline for a {s['state']} session.",
                         "needed_from_you": "Answer the demo question" if needs else "Nothing",
                         "next_steps": ["Reply \"use SQLite\" to the agent", "Run `make test` locally"]}
    return out


def build(code_root: str, out: str, name: str, python: str) -> dict:
    """Render the dashboard and menu bar for the fake sessions with the code in `code_root`."""
    work = tempfile.mkdtemp(prefix="afcc-fixtures-")
    try:
        shutil.copytree(os.path.join(code_root, "monitor"), os.path.join(work, "monitor"))
        shutil.copy(os.path.join(code_root, "sessions.toml"), os.path.join(work, "sessions.toml"))
        home = os.path.join(work, "home")
        expected = make_home(home, time.time())
        env = {"HOME": home, "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", "LANG": "en_US.UTF-8"}
        run = lambda *a: subprocess.run([python, "-I", *a], cwd=work, env=env, capture_output=True, text=True,  # noqa: E731
                                        timeout=180)
        first = run("monitor/run.py", "--no-ai")
        try:
            with open(os.path.join(work, "state", "latest.json")) as fh:
                latest = json.load(fh)
            with open(os.path.join(work, "state", "advice.json"), "w") as fh:
                json.dump(_advice(latest), fh)
        except (OSError, json.JSONDecodeError):
            latest = {}
        second = run("monitor/run.py", "--no-ai")
        menu = run("monitor/menubar.py")
        site = os.path.join(out, "site", name)
        os.makedirs(site, exist_ok=True)
        page = os.path.join(work, "dashboard", "index.html")
        if os.path.exists(page):
            shutil.copy(page, os.path.join(site, "index.html"))
        menu_path = os.path.join(out, f"menubar-{name}.txt")
        with open(menu_path, "w") as fh:
            fh.write(menu.stdout + (f"\n--- stderr ---\n{menu.stderr}" if menu.stderr else ""))
        got = {s["name"]: s["state"] for s in latest.get("sessions", [])}
        return {"sweep": {"exit": second.returncode, "output": (first.stderr + second.stdout + second.stderr)[-2000:]},
                "menubar": {"exit": menu.returncode, "file": menu_path},
                "page": os.path.exists(os.path.join(site, "index.html")),
                "expected_states": expected, "collected_states": got}
    finally:
        shutil.rmtree(work, ignore_errors=True)
