"""Session discovery across agent apps, plus readers for the apps collect.py doesn't cover.

discover() returns watch entries ({kind, id, name, app, ...}) for every session that is running or
was active within the configured window, so new sessions join the monitor on the next sweep.
Everything here is read-only.
"""
from __future__ import annotations

import fnmatch
import glob
import json
import os
import re
import shutil
import subprocess
import time
from collections import Counter
from datetime import datetime

import factcache

HOME = os.path.expanduser("~")
CLAUDE_DIR = os.path.join(HOME, ".claude")
CODEX_DIR = os.path.join(HOME, ".codex")
DESKTOP_DIR = os.path.join(HOME, "Library", "Application Support", "Claude", "claude-code-sessions")
JUNIE_DIR = os.path.join(HOME, ".junie", "sessions")
FACTORY_DIR = os.path.join(HOME, ".factory", "sessions")
GEMINI_DIR = os.path.join(HOME, ".gemini", "tmp")
CURSOR_DIR = os.path.join(HOME, ".cursor", "chats")

ALL_SOURCES = ("claude", "codex", "air", "junie", "factory", "gemini", "cursor")
DEFAULT_EXCLUDE_CWD = ["*/Library/Application Support/Yab/agent/*"]
# First prompts that mark an IDE helper call rather than a working session.
DEFAULT_EXCLUDE_PROMPTS = ["Write a Git commit message*", "Generate a commit message*", "Summarize the following*"]

CODEX_APPS = {"Codex Desktop": "Codex app", "codex_cli_rs": "Codex CLI", "codex_exec": "Codex exec",
              "air-plugin:idea": "Air (IDE)"}
CLAUDE_APPS = {"cli": "CLI", "sdk-ts": "IDE / SDK", "sdk-cli": "SDK CLI", "claude-desktop": "Claude desktop",
               "claude-vscode": "VS Code"}


def _ts(s) -> float | None:
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return s / 1000 if s > 1e11 else float(s)
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _mtime(p: str) -> float:
    try:
        return os.path.getmtime(p)
    except OSError:
        return 0


def _match_any(value: str | None, patterns: list[str]) -> bool:
    return bool(value) and any(fnmatch.fnmatch(value, p) for p in patterns)


# --------------------------------------------------------------------------- Claude Code

def _claude_desktop_index() -> dict[str, dict]:
    """cliSessionId -> desktop-app metadata (title, archived) for sessions started in the Claude desktop app."""
    out: dict[str, dict] = {}
    for f in glob.glob(os.path.join(DESKTOP_DIR, "*", "*", "local_*.json")):
        try:
            with open(f) as fh:
                d = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        for key in {d.get("cliSessionId"), d.get("lastAssistantCliSessionId")} - {None}:
            out[key] = {"title": d.get("title"), "archived": bool(d.get("isArchived")), "cwd": d.get("cwd")}
    return out


def _first_meta(path: str) -> tuple[str | None, str | None]:
    """(cwd, entrypoint) from the first transcript lines that carry them."""
    try:
        with open(path, errors="replace") as fh:
            for i, line in enumerate(fh):
                if '"cwd"' in line:
                    try:
                        d = json.loads(line)
                        return d.get("cwd"), d.get("entrypoint")
                    except json.JSONDecodeError:
                        pass
                if i > 60:
                    break
    except OSError:
        pass
    return None, None


def discover_claude(window_s: float, exclude_cwd: list[str], include_headless: bool = False, cache=None) -> list[dict]:
    now = time.time()
    registry = []
    for f in glob.glob(os.path.join(CLAUDE_DIR, "sessions", "*.json")):
        try:
            with open(f) as fh:
                registry.append(json.load(fh))
        except (OSError, json.JSONDecodeError):
            continue
    desktop = _claude_desktop_index()
    out, seen = [], set()
    for r in registry:
        sid = r.get("sessionId")
        try:
            os.kill(r.get("pid") or 0, 0)
            alive = bool(r.get("pid"))
        except ProcessLookupError:
            alive = False
        except PermissionError:
            alive = True
        if not sid or not alive or _match_any(r.get("cwd"), exclude_cwd):
            continue
        seen.add(sid)
        out.append({"kind": "claude", "id": sid, "name": r.get("name"),
                    "app": CLAUDE_APPS.get(r.get("entrypoint"), r.get("entrypoint") or "Claude Code")})
    for path in glob.glob(os.path.join(CLAUDE_DIR, "projects", "*", "*.jsonl")):
        sid = os.path.basename(path)[:-6]
        if sid in seen or now - _mtime(path) > window_s:
            continue
        meta = desktop.get(sid, {})
        if meta.get("archived"):
            continue
        # The first lines never change, so the cached answer holds while the file only grows.
        if cache is not None:
            cwd, entrypoint = cache.memo("first-meta", path, lambda: [*_first_meta(path)], grows=True)
        else:
            cwd, entrypoint = _first_meta(path)
        cwd = meta.get("cwd") or cwd
        if _match_any(cwd, exclude_cwd):
            continue
        if entrypoint == "sdk-cli" and not include_headless:
            continue  # finished `claude -p` / SDK run: nobody waits on it
        seen.add(sid)
        out.append({"kind": "claude", "id": sid, "name": meta.get("title"), "path": path,
                    "app": "Claude desktop" if meta else "Claude Code"})
    return out


# --------------------------------------------------------------------------- Codex

def codex_rollouts(codex_dir: str | None = None) -> list[str]:
    """Every Codex rollout file, listed once per run instead of one glob per thread."""
    codex_dir = codex_dir or CODEX_DIR
    return (glob.glob(os.path.join(codex_dir, "sessions", "*", "*", "*", "rollout-*.jsonl*"))
            + glob.glob(os.path.join(codex_dir, "archived_sessions", "rollout-*.jsonl*")))


def discover_codex(window_s: float, collapse_repeats: bool, cache=None) -> list[dict]:
    now = time.time()
    idx: dict[str, dict] = {}
    p = os.path.join(CODEX_DIR, "session_index.jsonl")
    if not os.path.exists(p):
        return []
    rollouts = sorted(f for f in codex_rollouts() if os.sep + "archived_sessions" + os.sep not in f)
    with open(p, errors="replace") as fh:
        for line in fh:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("id"):
                idx[e["id"]] = e
    recent = [e for e in idx.values() if now - (_ts(e.get("updated_at")) or 0) <= window_s]
    recent.sort(key=lambda e: e.get("updated_at", ""), reverse=True)
    out, names = [], set()
    for e in recent:
        meta = _codex_meta(e["id"], rollouts, cache)
        if meta.get("subagent"):
            continue
        name = e.get("thread_name") or e["id"]
        if collapse_repeats and name in names:
            continue  # recurring automation: keep only the latest run
        names.add(name)
        out.append({"kind": "codex", "id": e["id"], "name": name,
                    "app": CODEX_APPS.get(meta.get("originator"), meta.get("originator") or "Codex")})
    return out


def _codex_meta(thread_id: str, rollouts: list[str] | None = None, cache=None) -> dict:
    if rollouts is None:
        hits = sorted(glob.glob(os.path.join(CODEX_DIR, "sessions", "*", "*", "*", f"rollout-*{thread_id}.jsonl*")))
    else:  # sorted listing from codex_rollouts()
        hits = [f for f in rollouts if os.path.basename(f).startswith("rollout-")
                and os.path.basename(f).endswith((f"{thread_id}.jsonl", f"{thread_id}.jsonl.zst"))]
    if not hits:
        return {}
    path = hits[-1]
    if cache is not None:  # the first line never changes
        return cache.memo("codex-meta", path, lambda: _codex_first_meta(path), grows=True)
    return _codex_first_meta(path)


def _codex_first_meta(path: str) -> dict:
    try:
        if path.endswith(".zst"):
            with factcache.open_zstd(path) as fh:  # before 3.14: no metadata; collect says why it can't be read
                first = fh.readline()
        else:
            with open(path, errors="replace") as fh:
                first = fh.readline()
        p = json.loads(first).get("payload") or {}
    except Exception:
        return {}
    src = p.get("source")
    return {"originator": p.get("originator"), "subagent": isinstance(src, dict) and "subagent" in src}


# --------------------------------------------------------------------------- Air cloud tasks

AIR_STATE = [  # (substring of Air status, monitor state)
    ("input", "question"), ("waiting", "question"), ("approval", "blocked"), ("paused", "blocked"),
    ("running", "working"), ("progress", "working"), ("queued", "working"), ("starting", "working"),
    ("pending", "working"), ("fail", "stalled"), ("error", "stalled"), ("cancel", "ended"),
    ("complete", "ready"), ("succeed", "ready"), ("success", "ready"), ("done", "ready"), ("finish", "ready"),
]


AIR_LIST_KEYS = ("tasks", "items", "data", "sessions", "results")
AIR_UNREAD = "Air cloud tasks couldn't be read: the Air CLI's reply {what}, which the monitor doesn't know yet."


def aircli_path() -> str | None:
    exe = shutil.which("aircli") or os.path.join(HOME, ".local", "bin", "aircli")
    return exe if os.path.exists(exe) else None


def discover_air(window_s: float, timeout: int = 60) -> tuple[list[dict], str | None]:
    """Air cloud tasks via `aircli --json cloud list`. Returns (entries with facts pre-filled, notice).

    The reader guesses common field names; a reply it can't place gives a notice naming the fields it saw,
    rather than no tasks and no word."""
    exe = aircli_path()
    if not exe:
        return [], None
    try:
        proc = subprocess.run([exe, "--json", "cloud", "list", "--all", "--status", "--limit", "100"],
                              capture_output=True, text=True, timeout=timeout, cwd=HOME)
        data = json.loads(proc.stdout.strip() or proc.stderr.strip() or "null")
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as exc:
        return [], f"Air cloud tasks couldn't be read ({exc.__class__.__name__})."
    if isinstance(data, dict) and data.get("error"):
        msg = str(data["error"].get("message", ""))
        if any(k in msg.lower() for k in ("expired", "token", "login", "authentication", "sign in")):
            return [], "Air cloud tasks are off the scope: the Air CLI sign-in expired. Run `aircli login` to bring them back."
        return [], f"Air cloud tasks couldn't be read: {msg[:200]}"
    items = data if isinstance(data, list) else next(
        (data.get(k) for k in AIR_LIST_KEYS if isinstance(data, dict) and isinstance(data.get(k), list)), None)
    if items is None:
        if isinstance(data, dict) and data:
            return [], AIR_UNREAD.format(what=f"has no task list (fields: {', '.join(sorted(map(str, data))[:12])})")
        items = []
    dicts = [it for it in items if isinstance(it, dict)]
    if dicts and not any(it.get("id") or it.get("taskId") or it.get("task_id") for it in dicts):
        fields = sorted({str(k) for it in dicts for k in it})
        return [], AIR_UNREAD.format(what=f"lists {len(dicts)} tasks without an id (fields: {', '.join(fields[:12])})")
    now, out = time.time(), []
    for it in items:
        if not isinstance(it, dict):
            continue
        tid = it.get("id") or it.get("taskId") or it.get("task_id")
        status = str(it.get("status") or it.get("state") or "").lower()
        updated = _ts(it.get("updatedAt") or it.get("updated_at") or it.get("finishedAt") or it.get("createdAt") or it.get("created_at"))
        active = any(k in status for k in ("run", "progress", "queue", "start", "pend", "wait", "input", "approval", "paus"))
        if not tid or (not active and now - (updated or 0) > window_s):
            continue
        state = next((st for key, st in AIR_STATE if key in status), "your_turn")
        title = it.get("title") or it.get("name") or it.get("prompt") or it.get("task") or str(tid)
        out.append({"kind": "air", "id": str(tid), "name": str(title)[:60], "app": "Air cloud", "facts": {
            "found": True, "title": str(title), "cwd": it.get("repository") or it.get("repo") or it.get("project"),
            "agent_status": status, "process": "cloud", "last_activity_ts": updated,
            "last_user": str(it.get("prompt") or "")[:1200] or None,
            "last_assistant": str(it.get("summary") or it.get("result") or it.get("message") or "")[:1200] or None,
            "pending": [], "pr_links": [], "recent_errors": [],
            "air_state": state, "resume_cmd": f"aircli cloud status {tid}",
        }})
    return out, None


# --------------------------------------------------------------------------- Junie, Factory Droid, Gemini CLI, Cursor CLI

def discover_files(kind: str, window_s: float) -> list[dict]:
    now = time.time()
    pats = {
        "junie": os.path.join(JUNIE_DIR, "*", "transcript.md"),
        "factory": os.path.join(FACTORY_DIR, "*", "*.jsonl"),
        "gemini": os.path.join(GEMINI_DIR, "*", "chats", "*.json"),
        "cursor": os.path.join(CURSOR_DIR, "*", "*", "meta.json"),
    }
    out = []
    for p in glob.glob(pats[kind]):
        if now - _mtime(p) > window_s:
            continue
        sid = {"junie": lambda: os.path.basename(os.path.dirname(p)),
               "factory": lambda: os.path.basename(p)[:-6],
               "gemini": lambda: os.path.basename(p)[:-5],
               "cursor": lambda: os.path.basename(os.path.dirname(p))}[kind]()
        out.append({"kind": kind, "id": sid, "path": p,
                    "app": {"junie": "Junie", "factory": "Factory Droid", "gemini": "Gemini CLI", "cursor": "Cursor CLI"}[kind]})
    return out


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") in ("text", None) and c.get("text"))
    return ""


def read_file_session(entry: dict, cache=None) -> dict:
    """Facts for Junie / Factory / Gemini / Cursor sessions, in collect.py's shape.

    With a FactCache, Junie, Factory and Gemini files are parsed again only when they change."""
    kind, path = entry["kind"], entry["path"]
    mt = _mtime(path)
    if kind == "cursor":
        m, mt = _cursor_messages(path, mt)
    elif cache is not None:
        m = cache.memo(f"file-{kind}", path, lambda: _file_messages(kind, path))
    else:
        m = _file_messages(kind, path)
    recent = time.time() - mt < 600
    return {
        "found": True, "cwd": m["cwd"], "title": m["title"],
        "first_user": m["first_user"],
        "last_user": m["last_user"], "last_user_ts": m["last_user_ts"],
        "last_assistant": m["last_assistant"], "last_assistant_ts": m["last_assistant_ts"],
        "last_activity_ts": max(m["max_ts"] or 0, mt),
        "agent_status": "busy" if (recent and m["last_role"] == "user") else "idle",
        "process": "unknown", "pending": [], "recent_errors": [], "interrupted": False,
        "pr_links": [], "resume_cmd": None,
        "content_limited": kind == "cursor",
    }


def _summary(msgs: list[tuple[str, str, float | None]], cwd: str | None, title: str | None) -> dict:
    users = [m for m in msgs if m[0] == "user"]
    assistants = [m for m in msgs if m[0] == "assistant"]
    return {
        "cwd": cwd, "title": title,
        "first_user": users[0][1] if users else None,
        "last_user": users[-1][1] if users else None, "last_user_ts": users[-1][2] if users else None,
        "last_assistant": assistants[-1][1] if assistants else None,
        "last_assistant_ts": assistants[-1][2] if assistants else None,
        "max_ts": max((m[2] for m in msgs if m[2]), default=None),
        "last_role": msgs[-1][0] if msgs else None,
    }


def _cursor_messages(path: str, mt: float) -> tuple[dict, float]:
    with open(path) as fh:
        meta = json.load(fh)
    mt = _ts(meta.get("updatedAtMs")) or mt
    msgs: list[tuple[str, str, float | None]] = []
    hist = os.path.join(os.path.dirname(path), "prompt_history.json")
    if os.path.exists(hist):
        try:
            h = json.load(open(hist))
            prompts = h if isinstance(h, list) else h.get("prompts") or []
            if prompts:
                last = prompts[-1]
                msgs.append(("user", last if isinstance(last, str) else str(last.get("text") or last), mt))
        except (json.JSONDecodeError, OSError):
            pass
    return _summary(msgs, meta.get("cwd"), None), mt


def _file_messages(kind: str, path: str) -> dict:
    """First and last prompts and the last reply of a Junie, Factory or Gemini session file."""
    msgs: list[tuple[str, str, float | None]] = []  # (role, text, ts)
    cwd = title = None
    if kind == "junie":
        with open(path, errors="replace") as fh:
            body = fh.read()
        for m in re.finditer(r"^## (User|Assistant|Agent|Junie)\s*\n(.*?)(?=^## |\Z)", body, re.M | re.S):
            msgs.append(("user" if m.group(1) == "User" else "assistant", m.group(2).strip(), None))
    elif kind == "factory":
        with open(path, errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get("type") == "session_start":
                    cwd, title = d.get("cwd"), d.get("sessionTitle") or d.get("title")
                elif d.get("type") == "message":
                    m = d.get("message") or {}
                    t = _text_of(m.get("content"))
                    if t:
                        msgs.append((m.get("role"), t, _ts(d.get("timestamp"))))
    elif kind == "gemini":
        with open(path, errors="replace") as fh:
            d = json.load(fh)
        for m in d.get("messages") or []:
            t = _text_of(m.get("content"))
            if t:
                msgs.append(("user" if m.get("type") == "user" else "assistant", t, _ts(m.get("timestamp"))))
        root = os.path.join(os.path.dirname(os.path.dirname(path)), ".project_root")
        if os.path.exists(root):
            cwd = open(root).read().strip()
    return _summary(msgs, cwd, title)


# --------------------------------------------------------------------------- what each source found

SOURCE_LABELS = {"claude": "Claude Code", "codex": "Codex", "air": "Air cloud", "junie": "Junie",
                 "factory": "Factory Droid", "gemini": "Gemini CLI", "cursor": "Cursor CLI"}


def _installed(kind: str) -> bool:
    if kind == "air":
        return aircli_path() is not None
    return os.path.isdir({"claude": CLAUDE_DIR, "codex": CODEX_DIR, "junie": JUNIE_DIR, "factory": FACTORY_DIR,
                          "gemini": GEMINI_DIR, "cursor": CURSOR_DIR}[kind])


def source_report(cfg: dict, sessions: list[dict], notices: list[str] | None = None) -> list[dict]:
    """Per source: {"source", "label", "status" (ok | off | missing | error), "count", "unreadable", "detail"},
    from one sweep's sessions and notices. Shown on the first-run page and by ./afcc doctor."""
    d = cfg.get("discover", {})
    on = d.get("sources", list(ALL_SOURCES)) if d.get("enabled", True) else []
    days = d.get("active_days", 3)
    counts = Counter(s.get("kind") for s in sessions)
    unreadable = Counter(s.get("kind") for s in sessions if s.get("state") == "not_found")
    air_note = next((n for n in notices or [] if n.startswith("Air cloud")), None)
    out = []
    for k in ALL_SOURCES:
        n, bad = counts.get(k, 0), unreadable.get(k, 0)
        if k not in on:
            status, detail = "off", "turned off in sessions.toml ([discover] sources)"
        elif k == "air" and air_note:
            status, detail = "error", air_note
        elif not n and not _installed(k):
            status, detail = "missing", "not on this Mac" if k != "air" else "Air CLI (aircli) not installed"
        else:
            status = "ok"
            detail = f"{n} session{'s' if n != 1 else ''} running or active in the last {float(days):g} days"
            if bad:
                detail += f", {bad} can't be read"
        out.append({"source": k, "label": SOURCE_LABELS[k], "status": status, "count": n, "unreadable": bad,
                    "detail": detail})
    return out


# --------------------------------------------------------------------------- entry point

def discover(cfg: dict, cache=None) -> tuple[list[dict], list[str]]:
    """Build the watch list: discovered sessions + pinned ones, minus exclusions. Returns (entries, notices).

    With a factcache.FactCache, facts read from the first lines of session files are reused."""
    d = cfg.get("discover", {})
    pins = cfg.get("session", [])
    excluded_ids = {x.get("id") for x in cfg.get("exclude", []) if x.get("id")}
    excluded_names = [x["name"] for x in cfg.get("exclude", []) if x.get("name")]
    notices: list[str] = []
    entries: list[dict] = []
    if d.get("enabled", True):
        window = float(d.get("active_days", 3)) * 86400
        sources = d.get("sources", list(ALL_SOURCES))
        exclude_cwd = d.get("exclude_cwd", DEFAULT_EXCLUDE_CWD)
        if "claude" in sources:
            entries += discover_claude(window, exclude_cwd, d.get("include_headless", False), cache)
        if "codex" in sources:
            entries += discover_codex(window, d.get("collapse_repeats", True), cache)
        if "air" in sources:
            air, note = discover_air(window)
            entries += air
            if note:
                notices.append(note)
        for k in ("junie", "factory", "gemini", "cursor"):
            if k in sources:
                entries += discover_files(k, window)
    # Pins first so their names win; then dedupe by (kind, id).
    merged, seen = [], set()
    for e in [dict(p, pinned=True) for p in pins] + entries:
        key = (e.get("kind", "claude"), e.get("id") or e.get("name"))
        if key in seen or e.get("id") in excluded_ids or _match_any(e.get("name"), excluded_names):
            continue
        seen.add(key)
        merged.append(e)
    return merged, notices
