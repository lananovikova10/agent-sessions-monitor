"""SwiftBar plugin output for Agent Flight Control Center.

Run by the SwiftBar wrapper in menubar/ every minute. Re-reads session states live (no AI, read-only; files
that didn't change are not read again, see factcache.py), pairs them with the cached advice, and re-renders
the dashboard page with the same states. When a session has needed you for a couple of minutes and its advice
is older than its latest activity, it starts a background job that asks for advice for just that session.

  menubar.py                 print the SwiftBar menu (and update the dashboard page)
  menubar.py --copy KEY      copy that session's resume command to the clipboard
  menubar.py --open KEY      put you back in that session: its web page, its running window, or a new terminal
                             window running its resume command (see launch.py)
  menubar.py --show KEY      open the dashboard at that session's strip
  menubar.py --sweep         start a full sweep with advice in the background
  menubar.py --advise KEY..  ask for advice for these sessions now (started by the menu, in the background)
  menubar.py --dismiss HOW KEY [FINGERPRINT]
                             snooze (1h, tomorrow, change), mark done or mute a session (see dismiss.py)
  menubar.py --undismiss KEY bring a dismissed session back
Dismissals are stored in state/dismissed.json only.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import textwrap
import time
import tomllib
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import advise as advise_mod  # noqa: E402
import collect  # noqa: E402
import dismiss  # noqa: E402
import factcache  # noqa: E402
import launch  # noqa: E402
import render  # noqa: E402
import run as run_mod  # noqa: E402
import sources  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.path.join(ROOT, "state")
DASHBOARD = os.path.join(ROOT, "dashboard", "index.html")
PY = sys.executable
ADVISE_LOCK = os.path.join(STATE_DIR, "advise.lock")
ASKED = os.path.join(STATE_DIR, "advice-asked.json")  # key -> fingerprint advice was last asked for
ADVICE_DELAY_S = 120  # a session must have needed you this long without new activity before advice is asked
ADVICE_BATCH = 5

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


def _config() -> dict:
    with open(os.path.join(ROOT, "sessions.toml"), "rb") as fh:
        return tomllib.load(fh)


def snapshot() -> tuple[list[dict], dict, dict]:
    """Live sessions (Air taken from the last sweep, since it needs the network) + cached advice + last sweep."""
    cfg = _config()
    latest = _load(os.path.join(STATE_DIR, "latest.json"), {})
    d = dict(cfg.get("discover", {}))
    d["sources"] = [x for x in d.get("sources", list(sources.ALL_SOURCES)) if x != "air"]
    facts = factcache.FactCache(os.path.join(STATE_DIR, "facts.json"))
    entries, _ = sources.discover(dict(cfg, discover=d), facts)
    live = collect.collect(entries, d.get("exclude_prompts"), facts)
    try:
        facts.save()
    except OSError:
        pass  # only a cache: the next tick reads the files again
    live += [s for s in latest.get("sessions", []) if s.get("kind") == "air"]
    seen = _load(os.path.join(STATE_DIR, "seen.json"), {})
    for s in live:
        first = seen.get(s["key"])
        s["is_new"] = first is None or (bool(first) and time.time() - first < 5400)
    dismiss.apply(live, dismiss.load(_dismissed_path()), time.time())
    advice = _load(os.path.join(STATE_DIR, "advice.json"), {})
    return live, advice, latest


def _dismissed_path() -> str:
    return os.path.join(STATE_DIR, "dismissed.json")


def write_page(sessions: list[dict], advice: dict, latest: dict, now: float) -> None:
    """Re-render the dashboard with the live states, so it matches the menu within a minute."""
    os.makedirs(os.path.dirname(DASHBOARD), exist_ok=True)
    render.render(sessions, advice, DASHBOARD, error=latest.get("error"), notices=latest.get("notices"),
                  checked_at=latest.get("checked_at"), live_at=now,
                  next_at=render.next_check(now, run_mod.HOURS, run_mod.WEEKDAYS))


def due_for_advice(sessions: list[dict], advice: dict, asked: dict, now: float) -> list[str]:
    """Sessions that need you, whose advice is older than their latest activity, that have been quiet for
    ADVICE_DELAY_S, and for whose current facts advice wasn't asked yet. At most ADVICE_BATCH."""
    due = []
    for s in sessions:
        a = advice.get(s["key"], {})
        if s.get("kind") == "air" or s["state"] not in render.RULE_NEEDS_YOU or not s.get("fingerprint") \
                or s.get("dismissed"):
            continue
        if a.get("fingerprint") == s["fingerprint"] or asked.get(s["key"]) == s["fingerprint"]:
            continue
        if now - (s.get("last_activity_ts") or 0) < ADVICE_DELAY_S:
            continue
        due.append(s["key"])
    return due[:ADVICE_BATCH]


def _busy(lock_path: str) -> bool:
    try:
        with open(lock_path, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True


def request_advice(sessions: list[dict], advice: dict, now: float) -> list[str]:
    """From the menu bar plugin's tick only (menubar/afcc.1m.sh exports AFCC_MENUBAR=1; SwiftBar's own
    variable covers a plugin installed before that): start a background advice job for the sessions due.
    Direct runs (tests, the bug hunter) never start one. Returns their keys."""
    from_plugin = os.environ.get("AFCC_MENUBAR") == "1" or bool(os.environ.get("SWIFTBAR_PLUGIN_PATH"))
    if not from_plugin or not _config().get("monitor", {}).get("live_advice", True):
        return []
    asked = _load(ASKED, {})
    keys = due_for_advice(sessions, advice, asked, now)
    if not keys or _busy(ADVISE_LOCK):
        return []
    fingerprints = {s["key"]: s.get("fingerprint") for s in sessions}
    run_mod._save_json(ASKED, {k: v for k, v in asked.items() if k in fingerprints} | {k: fingerprints[k] for k in keys})
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    with open(os.path.join(ROOT, "logs", "monitor.log"), "a") as log:
        subprocess.Popen([PY, "-I", os.path.abspath(__file__), "--advise", *keys], cwd=ROOT, stdout=log, stderr=log,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    return keys


def advise_now(keys: list[str]) -> None:
    """Advice for a few sessions, merged into the advice cache; then the page is re-rendered."""
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(ADVISE_LOCK, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # another job is running
        started = time.time()
        sessions, advice, latest = snapshot()
        todo = [s for s in sessions if s["key"] in keys]
        if not todo:
            return
        settings = _config().get("monitor", {})
        fresh, error = advise_mod.advise(todo, advice, model=settings.get("model", "sonnet"),
                                         timeout=int(settings.get("advice_timeout_s", 300)))
        good = {k: v for k, v in fresh.items() if not v.get("stale")}
        if good:
            advise_mod.save_cache(os.path.join(STATE_DIR, "advice.json"), good)
        # The advice call can take minutes; render states read now, not those from before it.
        sessions, advice, latest = snapshot()
        write_page(sessions, advice, latest, time.time())
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} advice for {len(good)} of {len(todo)} sessions that need you "
              f"in {time.time() - started:.0f}s" + (f"; advice error: {error}" if error else ""))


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


def action(text: str, *args: str, refresh: bool = True, **params) -> str:
    """A menu item that runs this script with args, then (unless refresh=False) refreshes the menu."""
    argv = {f"param{i}": v for i, v in enumerate(["-I", os.path.abspath(__file__), *args], start=1)}
    return line(text, bash=PY, **argv, terminal="false", refresh="true" if refresh else None, **params)


def open_item(s: dict) -> str | None:
    """The submenu item that puts you back in the session (see launch.py), if it can."""
    how = launch.plan(s)
    if how == "web":
        return line(f"--{launch.LABEL[how]}", href=launch.web_url(s), sfimage="safari")
    if how:
        return action(f"--{launch.LABEL[how]}", "--open", s["key"], refresh=False,
                      sfimage="terminal" if how == "terminal" else "macwindow")
    return None


def dismiss_items(s: dict, mine: bool) -> list[str]:
    """Submenu items to snooze, mark done or mute a session, or to bring a dismissed one back."""
    key, fp = s["key"], s.get("fingerprint") or ""
    if s.get("dismissed"):
        return ["-----", action("--Bring back", "--undismiss", key, sfimage="arrow.uturn.backward")]
    out = ["-----"]
    if mine:
        out += [line("--Snooze", sfimage="moon.zzz"),
                action("----For 1 hour", "--dismiss", "1h", key),
                action("----Until tomorrow morning", "--dismiss", "tomorrow", key),
                action("----Until it changes", "--dismiss", "change", key, fp),
                action("--Done · hide until new activity", "--dismiss", "done", key, fp, sfimage="checkmark.circle")]
    out.append(action(f"--Mute automation · never flag “{s.get('name')}”", "--dismiss", "mute", key,
                      sfimage="speaker.slash"))
    return out


def set_dismissal(how: str, key: str, fingerprint: str | None = None) -> None:
    """Record or undo ("undo") a dismissal in state/dismissed.json, then re-render the page. Never touches a session."""
    now = time.time()
    sessions, advice, latest = snapshot()
    s = next((x for x in sessions if x["key"] == key), None)
    if s is None:
        return  # gone since the menu was drawn
    path = _dismissed_path()
    if how == "undo":
        dismiss.undo(path, s)
    else:
        dismiss.dismiss(path, s, how, now, fingerprint, sessions)
    dismiss.apply(sessions, dismiss.load(path), now)
    write_page(sessions, advice, latest, now)


def menu() -> str:
    now = time.time()
    try:
        sessions, advice, latest = snapshot()
    except Exception as exc:  # never leave the menu bar blank
        return "\n".join([line("✈ !", color="#d84a43"), "---", line(f"Monitor error: {exc}"),
                          line("Open dashboard", href=f"file://{DASHBOARD}")])
    problems = []
    try:
        write_page(sessions, advice, latest, now)
    except Exception as exc:  # the menu still shows
        problems.append(f"The dashboard couldn't be updated: {exc}")
    try:
        asking = request_advice(sessions, advice, now)
    except Exception as exc:
        asking = []
        problems.append(f"Advice couldn't be requested: {exc}")
    waiting = [s for s in sessions if render.needs_you(s, advice.get(s["key"], {}))]
    urgent = [s for s in waiting if advice.get(s["key"], {}).get("urgency") == "now" or s["state"] in ("blocked", "question")]

    out = [line(str(len(waiting)), sfimage="airplane", color=COLOR["blocked"] if urgent else None,
                tooltip=f"{len(waiting)} sessions waiting on you"), "---"]
    out.append(line(f"Agent Flight Control Center · {len(waiting)} of {len(sessions)} waiting on you", size=13))
    sweep = latest.get("checked_at")
    out.append(line(f"Status live · advice from sweep {time.strftime('%a %H:%M', time.localtime(sweep)) if sweep else 'never'}"
                    + (f" · asking for advice on {len(asking)} now" if asking else ""), color="gray", size=11))
    for p in problems:
        out.append(line(p, color="#d84a43", size=11, length=80))
    for n in latest.get("notices") or []:
        out.append(line(f"NOTAM: {n}", color="#cfa628", size=11, length=80))
    out.append("---")

    by_state: dict[str, list[dict]] = {}
    for s in sessions:  # snoozed, done and muted sessions wait in their own group at the bottom
        by_state.setdefault("dismissed" if s.get("dismissed") else s["state"], []).append(s)
    for state in sorted(by_state, key=lambda k: collect.STATE_ORDER.get(k, 99)):
        group = sorted(by_state[state], key=lambda s: -(s.get("last_activity_ts") or 0))
        label = "Dismissed" if state == "dismissed" else render.STATE_LABEL.get(state, (state,))[0]
        out.append(line(f"{label.upper()} · {len(group)}", size=11, color="gray"))
        for s in group:
            a = advice.get(s["key"], {})
            fresh = a.get("fingerprint") == s.get("fingerprint")
            mine = render.needs_you(s, a)
            title = f"{s['name']}  ·  {ago(s.get('last_activity_ts'), now)}" + ("  · NEW" if s.get("is_new") else "")
            out.append(action(title, "--show", s["key"], refresh=False, sfimage=SYMBOL.get(s["state"], "circle"),
                              color=COLOR.get(s["state"]) if mine else None,
                              tooltip=clean(a.get("headline") or s.get("reason") or "")))
            if s.get("dismissed"):
                out.append(line(f"--{s['dismissed'].get('label')} · "
                                f"{render.STATE_LABEL.get(s['state'], (s['state'],))[0]}", color="gray", size=12))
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
                out.append(line("--Advice is from before the latest activity; it refreshes a few minutes after the "
                                "session needs you, or at the next sweep.", color="gray", size=11))
            stamp = time.strftime("%a %d %b %H:%M", time.localtime(s["last_activity_ts"])) if s.get("last_activity_ts") else "—"
            out.append(line(f"--Last activity: {ago(s.get('last_activity_ts'), now)} ({stamp})", size=12))
            project = os.path.basename((s.get("cwd") or "").rstrip("/")) or "—"
            out.append(line(f"--{s.get('app') or s['kind']} · {project}", color="gray", size=11))
            item = open_item(s)
            if item:
                out.append(item)
            for p in (s.get("pr_links") or [])[-3:]:
                out.append(line(f"--Open PR #{p.get('number')} ({p.get('repo')})", href=p["url"], sfimage="arrow.up.right.square"))
            if s.get("resume_cmd"):
                out.append(line("--Copy resume command", bash=PY, param1="-I", param2=os.path.abspath(__file__),
                                param3="--copy", param4=s["key"], terminal="false", sfimage="doc.on.doc"))
            out += dismiss_items(s, mine)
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


def open_session(key: str) -> None:
    """Put you back in a session, read live at the click (see launch.py)."""
    sessions, _, _ = snapshot()
    s = next((x for x in sessions if x["key"] == key), None)
    if s is not None:
        launch.open_session(s, _config().get("monitor", {}).get("terminal"))


def show(key: str) -> None:
    """Open the dashboard at a session's strip. macOS drops the #fragment of a file URL it hands to the browser,
    so a small page next to the dashboard (our own output, like index.html) jumps there from inside the browser."""
    target = f"{os.path.basename(DASHBOARD)}#{urllib.parse.quote(render.anchor(key), safe=':-_.~')}"
    page = os.path.join(os.path.dirname(DASHBOARD), "show.html")
    os.makedirs(os.path.dirname(page), exist_ok=True)
    with open(page, "w") as fh:
        fh.write(render.jump_page(target))
    subprocess.run(["open", page])


def sweep() -> None:
    log = open(os.path.join(ROOT, "logs", "monitor.log"), "a")
    subprocess.Popen(["/bin/zsh", os.path.join(ROOT, "run.sh")], stdout=log, stderr=log, start_new_session=True)


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--copy":
        copy(sys.argv[2])
    elif len(sys.argv) > 2 and sys.argv[1] == "--open":
        open_session(sys.argv[2])
    elif len(sys.argv) > 2 and sys.argv[1] == "--show":
        show(sys.argv[2])
    elif len(sys.argv) > 1 and sys.argv[1] == "--sweep":
        sweep()
    elif len(sys.argv) > 2 and sys.argv[1] == "--advise":
        advise_now(sys.argv[2:])
    elif len(sys.argv) > 3 and sys.argv[1] == "--dismiss" and sys.argv[2] in dismiss.ACTIONS:
        set_dismissal(sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else None)
    elif len(sys.argv) > 2 and sys.argv[1] == "--undismiss":
        set_dismissal("undo", sys.argv[2])
    else:
        print(menu())
