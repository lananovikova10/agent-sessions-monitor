"""Read-only collector: turns Claude Code and Codex session files into a compact snapshot.

Never writes to a session or its files. Output: one dict per watched session with
facts (status, idle time, last exchange, pending tools, PR links) and a rule-based state.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shlex
import time
from datetime import datetime, timezone

import factcache
import hooks

HOME = os.path.expanduser("~")
CLAUDE_DIR = os.path.join(HOME, ".claude")
CODEX_DIR = os.path.join(HOME, ".codex")

# Tools that legitimately stay pending for a long time while the agent works.
LONG_RUNNING_TOOLS = {"Agent", "Task", "Workflow", "Monitor", "ScheduleWakeup", "Bash", "WebFetch", "WebSearch"}
# Tools whose pending call means the agent is asking the user something.
ASKING_TOOLS = {"AskUserQuestion", "ExitPlanMode", "EnterPlanMode"}

# Slash commands that don't say anything about the task; skipped as "last prompt".
HOUSEKEEPING_COMMANDS = {"/compact", "/clear", "/context", "/cost", "/model", "/config", "/status", "/help",
                         "/resume", "/rename", "/exit", "/fast", "/effort", "/usage", "/memory", "/doctor"}

STALL_MINUTES = 30         # busy but no transcript activity for this long -> stalled
PERMISSION_MINUTES = 3      # non-long-running tool pending this long while busy -> likely permission prompt
DORMANT_HOURS = 48          # your turn, untouched this long -> dormant
TEXT_LIMIT = 1200

# Severity order for sorting (lower = more urgent).
STATE_ORDER = {
    "blocked": 0, "question": 1, "ready": 2, "stalled": 3, "your_turn": 4,
    "working": 5, "dormant": 6, "ended": 7, "not_found": 8,
}


def _now() -> float:
    return time.time()


def _parse_ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _clip(text: str | None, n: int = TEXT_LIMIT) -> str:
    if not text:
        return ""
    text = text.strip()
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _tail_clip(text: str | None, n: int = TEXT_LIMIT) -> str:
    """Keep the end of a message, where questions and hand-offs usually are."""
    if not text:
        return ""
    text = text.strip()
    return text if len(text) <= n else "…" + text[-(n - 1):].lstrip()


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


_QUESTION_MARK = re.compile(r"\?(?=[\s*_)\]\"']|$)")
_ASKING_PHRASE = re.compile(r"\b(let me know|tell me (if|whether|which)|should I|do you want|want me to|"
                            r"if you'?re happy|shall I|which (one|option) )", re.I)
# A question sentence that speaks to the user or asks for a go-ahead.
_ADDRESSES_YOU = re.compile(r"\b(you|your|should I|want me|(can|could|may|shall) (I|we)|(ok|okay|ready) to|"
                            r"(does|do|is|are) (this|that|it) (look|sound|seem|work)|"
                            r"is (this|that|it) (ok|okay|fine|right|good))\b", re.I)
# Lines that may follow a question without answering it: blanks, markdown leftovers, list items (options).
_NOT_PROSE = re.compile(r"^[\s*_)\]\"'>#-]*$|^\s*([-*•+]|\d+[.)]|[A-Za-z][.)])\s")


def _ends_with_question(text: str) -> bool:
    """True when the closing part of a message asks the user something.

    A question the message goes on to answer in prose ("Why did it fail? Because…") doesn't count,
    unless it speaks to the user or asks for a go-ahead ("Ready to merge? Tests pass.").
    """
    t = re.sub(r"```.*?```", " ", text, flags=re.S)
    t = re.sub(r"`[^`]*`", " ", t)
    t = re.sub(r"\(?https?://\S+", " ", t)
    tail = t.strip()[-500:]
    marks = list(_QUESTION_MARK.finditer(tail))
    if marks:
        rest = tail[marks[-1].end():]
        if all(_NOT_PROSE.match(ln) for ln in rest.splitlines()):
            return True
        if any(_ADDRESSES_YOU.search(re.split(r"[.!?\n]\s", tail[:m.start()])[-1]) for m in marks):
            return True
        tail = rest
    return bool(_ASKING_PHRASE.search(tail))


# --------------------------------------------------------------------------- Claude Code

def _claude_registry() -> list[dict]:
    out = []
    for f in glob.glob(os.path.join(CLAUDE_DIR, "sessions", "*.json")):
        try:
            with open(f) as fh:
                out.append(json.load(fh))
        except (OSError, json.JSONDecodeError):
            continue
    return out


def _claude_transcript_path(cwd: str | None, session_id: str, hint: str | None = None) -> str | None:
    if cwd:
        p = os.path.join(CLAUDE_DIR, "projects", re.sub(r"[^A-Za-z0-9]", "-", cwd), f"{session_id}.jsonl")
        if os.path.exists(p):
            return p
    if hint and os.path.exists(hint):
        return hint
    hits = glob.glob(os.path.join(CLAUDE_DIR, "projects", "*", f"{session_id}.jsonl"))
    return hits[0] if hits else None


def _user_text(content) -> str | None:
    """Text the human typed (not tool results, not injected reminders)."""
    if isinstance(content, str):
        t = content
    elif isinstance(content, list):
        parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        if not parts:
            return None
        t = "\n".join(parts)
    else:
        return None
    t = t.strip()
    if not t or t.startswith("<") and ("command-" in t[:40] or "system-reminder" in t[:40] or "local-command" in t[:40]):
        # Slash-command wrappers: keep the command name if present.
        m = re.search(r"<command-name>([^<]+)</command-name>", t)
        if not m or m.group(1).strip() in HOUSEKEEPING_COMMANDS:
            return None
        args = re.search(r"<command-args>([^<]*)</command-args>", t)
        return (m.group(1).strip() + " " + (args.group(1).strip() if args else "")).strip()
    if t.startswith("[Request interrupted"):
        return None
    return t


def _claude_step(st: dict, line: str) -> None:
    """Apply one transcript line to the parse state (resumable, see factcache.fold)."""
    try:
        d = json.loads(line)
    except json.JSONDecodeError:
        return
    if not isinstance(d, dict):
        return
    if d.get("cwd") and not st.get("cwd"):
        st["cwd"] = d["cwd"]
    pending = st.setdefault("pending", {})
    typ = d.get("type")
    if typ == "ai-title":
        st["title"] = d.get("aiTitle") or st.get("title")
        return
    if typ == "custom-title":  # /rename
        st["custom_title"] = d.get("customTitle") or st.get("custom_title")
        return
    if typ == "pr-link":
        url = d.get("prUrl")
        if url:
            st.setdefault("pr_links", {})[url] ={"url": url, "number": d.get("prNumber"), "repo": d.get("prRepository"),
                          "ts": _parse_ts(d.get("timestamp"))}
        return
    if typ not in ("user", "assistant") or d.get("isSidechain"):
        return
    ts = _parse_ts(d.get("timestamp"))
    msg = d.get("message") or {}
    content = msg.get("content")
    if ts:
        st["last_activity_ts"] = max(st.get("last_activity_ts") or 0, ts)
        # A line holding only tool calls can't answer a prompt; anything else can.
        if not (typ == "assistant" and isinstance(content, list) and content and all(
                isinstance(c, dict) and c.get("type") == "tool_use" for c in content)):
            st["last_reply_ts"] = max(st.get("last_reply_ts") or 0, ts)
    if typ == "user":
        if isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and c.get("type") == "tool_result":
                    pending.pop(str(c.get("tool_use_id")), None)
                    if c.get("is_error"):
                        errors = st.setdefault("errors", [])
                        errors.append(_clip(json.dumps(c.get("content"))[:300], 300))
                        del errors[:-3]
        if d.get("isMeta"):
            return
        t = _user_text(content)
        if t:
            st["interrupted"] = False
            st["last_user"], st["last_user_ts"] = t, ts
            st["errors"] = []
        elif isinstance(content, list) and any(
            isinstance(c, dict) and str(c.get("text", "")).startswith("[Request interrupted") for c in content
        ):
            st["interrupted"] = True
    else:
        if not isinstance(content, list):
            return
        for c in content:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "text" and c.get("text", "").strip():
                st["last_assistant"], st["last_assistant_ts"] = c["text"], ts
            elif c.get("type") == "tool_use":
                inp = c.get("input") or {}
                pending[str(c.get("id"))] = {
                    "tool": c.get("name"),
                    "since": ts,
                    "summary": _clip(
                        inp.get("description") or inp.get("command") or inp.get("question")
                        or (inp.get("questions") or [{}])[0].get("question") if isinstance(inp, dict) else "",
                        300,
                    ),
                }


def _parse_claude_transcript(path: str, cache=None) -> dict:
    """Facts from a Claude Code transcript. With a FactCache, only the lines appended since last time are read."""
    st = factcache.fold(path, "claude", _claude_step, cache)
    return {
        "title": st.get("title"), "custom_title": st.get("custom_title"),
        "last_user": st.get("last_user"), "last_user_ts": st.get("last_user_ts"),
        "last_assistant": st.get("last_assistant"), "last_assistant_ts": st.get("last_assistant_ts"),
        "last_activity_ts": st.get("last_activity_ts"),
        "last_reply_ts": st.get("last_reply_ts"),
        "pending": [dict(p) for p in (st.get("pending") or {}).values()],
        "pr_links": [dict(p) for p in (st.get("pr_links") or {}).values()][-3:],
        "recent_errors": list(st.get("errors") or [])[-3:],
        "interrupted": bool(st.get("interrupted")),
        "transcript_cwd": st.get("cwd"),
    }


def collect_claude(entry: dict, registry: list[dict], cache=None) -> dict:
    sid, name = entry.get("id"), entry.get("name")
    meta = next((r for r in registry if sid and r.get("sessionId") == sid), None)
    if meta is None and name:
        meta = next((r for r in registry if r.get("name") == name), None)
    session_id = (meta or {}).get("sessionId") or sid
    cwd = (meta or {}).get("cwd")
    path = None
    if session_id:
        hint = entry.get("path") if session_id == sid else None  # found by discovery; saves a glob
        path = _claude_transcript_path(cwd, session_id, hint)
    facts = _parse_claude_transcript(path, cache) if path else {}
    transcript_cwd = facts.pop("transcript_cwd", None)
    cwd = cwd or transcript_cwd
    # Your own name (/rename) first, then the desktop app's title, then the AI title.
    facts["title"] = facts.pop("custom_title", None) or entry.get("title") or facts.get("title")
    alive = bool(meta) and _pid_alive(meta.get("pid"))
    return {
        "kind": "claude",
        "key": f"claude:{sid or name}",
        "name": (meta or {}).get("name") or name or session_id,
        "session_id": session_id,
        "cwd": cwd,
        "process": "running" if alive else ("exited" if meta else "none"),
        "agent_status": (meta or {}).get("status") if alive else None,
        "status_since": ((meta or {}).get("statusUpdatedAt") or 0) / 1000 or None,
        "found": bool(path),
        "resume_cmd": (f"cd {shlex.quote(cwd)} && claude --resume {session_id}" if cwd else f"claude --resume {session_id}")
                      if session_id else None,
        "hook_events": hooks.read_events(session_id) if alive else {},
        **facts,
    }


# --------------------------------------------------------------------------- Codex

def _codex_index() -> dict[str, dict]:
    idx: dict[str, dict] = {}
    p = os.path.join(CODEX_DIR, "session_index.jsonl")
    if not os.path.exists(p):
        return idx
    with open(p, errors="replace") as fh:
        for line in fh:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("id"):
                idx[e["id"]] = e
    return idx


def _codex_rollout(thread_id: str, rollouts: list[str] | None = None) -> str | None:
    """Latest rollout file of a thread. `rollouts` is a listing from sources.codex_rollouts(), to save globs."""
    if rollouts is not None:
        hits = [p for p in rollouts if os.path.basename(p).startswith("rollout-")
                and os.path.basename(p).endswith((f"{thread_id}.jsonl", f"{thread_id}.jsonl.zst"))]
        active = sorted(p for p in hits if os.sep + "archived_sessions" + os.sep not in p)
        return (active or sorted(hits) or [None])[-1]
    pats = [
        os.path.join(CODEX_DIR, "sessions", "*", "*", "*", f"rollout-*{thread_id}.jsonl*"),
        os.path.join(CODEX_DIR, "archived_sessions", f"rollout-*{thread_id}.jsonl*"),
    ]
    for pat in pats:
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]
    return None


def _codex_step(st: dict, line: str) -> None:
    """Apply one rollout line to the parse state (resumable, see factcache.fold)."""
    try:
        d = json.loads(line)
    except json.JSONDecodeError:
        return
    if not isinstance(d, dict):
        return
    pending = st.setdefault("pending", {})
    ts = _parse_ts(d.get("timestamp"))
    if ts:
        st["last_activity_ts"] = max(st.get("last_activity_ts") or 0, ts)
    typ, p = d.get("type"), d.get("payload") or {}
    if typ == "session_meta":
        st["cwd"] = p.get("cwd") or st.get("cwd")
    elif typ == "event_msg":
        et = p.get("type")
        if et == "task_started":
            st["turn_open"], st["turn_started_ts"], st["aborted"] = True, ts, False
            pending.clear()
        elif et == "task_complete":
            st["turn_open"] = False
            if p.get("last_agent_message"):
                st["last_assistant"], st["last_assistant_ts"] = p["last_agent_message"], ts
        elif et == "turn_aborted":
            st["turn_open"], st["aborted"] = False, True
        elif et and ("approval" in et or "request_user_input" in et):
            pending[f"evt-{ts}"] = {"tool": et, "since": ts, "summary": _clip(json.dumps(p)[:300], 300)}
    elif typ == "response_item":
        pt = p.get("type")
        if pt == "message":
            texts = [c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict)]
            text = "\n".join(t for t in texts if t).strip()
            if not text:
                return
            if p.get("role") == "user" and not text.startswith("<"):
                st["last_user"], st["last_user_ts"] = text, ts
            elif p.get("role") == "assistant":
                st["last_assistant"], st["last_assistant_ts"] = text, ts
        elif pt in ("function_call", "custom_tool_call", "local_shell_call"):
            pending[str(p.get("call_id") or p.get("id") or ts)] = {
                "tool": p.get("name") or pt, "since": ts, "summary": _clip(str(p.get("arguments") or p.get("input") or ""), 300),
            }
        elif pt in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
            pending.pop(str(p.get("call_id")), None)


def _parse_codex_rollout(path: str, cache=None) -> dict:
    """Facts from a Codex rollout. With a FactCache, only the lines appended since last time are read."""
    st = factcache.fold(path, "codex", _codex_step, cache)
    turn_open = bool(st.get("turn_open"))
    return {
        "cwd": st.get("cwd"),
        "last_user": st.get("last_user"), "last_user_ts": st.get("last_user_ts"),
        "last_assistant": st.get("last_assistant"), "last_assistant_ts": st.get("last_assistant_ts"),
        "last_activity_ts": st.get("last_activity_ts"),
        "turn_open": turn_open, "turn_started_ts": st.get("turn_started_ts"),
        "interrupted": bool(st.get("aborted")),
        "pending": [dict(p) for p in (st.get("pending") or {}).values()] if turn_open else [],
        "pr_links": _pr_links(st.get("last_assistant")),
        "recent_errors": [],
    }


def _pr_links(text: str | None) -> list[dict]:
    if not text:
        return []
    urls = re.findall(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+", text)
    return [{"url": u, "number": int(u.rsplit("/", 1)[1]), "repo": u.split("/")[3] + "/" + u.split("/")[4]} for u in dict.fromkeys(urls)]


def collect_codex(entry: dict, index: dict[str, dict], cache=None, rollouts: list[str] | None = None) -> dict:
    tid, name = entry.get("id"), entry.get("name")
    meta = index.get(tid) if tid else None
    if meta is None and name:
        matches = [e for e in index.values() if e.get("thread_name") == name]
        meta = max(matches, key=lambda e: e.get("updated_at", "")) if matches else None
    thread_id = (meta or {}).get("id") or tid
    path = _codex_rollout(thread_id, rollouts) if thread_id else None
    facts = _parse_codex_rollout(path, cache) if path else {}
    return {
        "kind": "codex",
        "key": f"codex:{tid or name}",
        "name": name or (meta or {}).get("thread_name") or thread_id,
        "title": (meta or {}).get("thread_name"),
        "session_id": thread_id,
        "process": "unknown",
        "agent_status": ("busy" if facts.get("turn_open") else "idle") if facts else None,
        "found": bool(path),
        "resume_cmd": f"codex resume {thread_id}" if thread_id else None,
        **facts,
    }


# --------------------------------------------------------------------------- rules

def classify(s: dict, now: float) -> tuple[str, str]:
    """Return (state, one-line reason). Deterministic; the AI step only adds advice."""
    if not s.get("found"):
        if s.get("process") == "running":
            return "not_found", "Session is running but keeps no transcript (older Claude Code or helper agent), so it can't be read."
        return "not_found", "No session or transcript found. Check the id in sessions.toml."
    activity = s.get("last_activity_ts") or 0
    idle_min = (now - activity) / 60 if activity else None
    pending = s.get("pending") or []
    asking = [p for p in pending if p.get("tool") in ASKING_TOOLS or "approval" in str(p.get("tool")) or "request_user_input" in str(p.get("tool"))]
    if s["kind"] == "air":
        st = s.get("air_state") or "your_turn"
        return st, f"Air cloud task status: {s.get('agent_status') or 'unknown'}."
    if s["kind"] == "claude" and s.get("process") != "running":
        return "ended", "The session's process has exited. Resume it to continue."
    if s.get("content_limited") and s.get("agent_status") != "busy":
        return "your_turn", "Cursor CLI keeps only your prompts locally, so the agent's reply can't be read."
    status = s.get("agent_status")
    # Hook events (opt-in, see hooks.py) count while the transcript has nothing newer that could answer them
    # (a line with only tool calls can't).
    replied = s["last_reply_ts"] or 0 if "last_reply_ts" in s else activity
    events = {k: e for k, e in (s.get("hook_events") or {}).items() if e.get("ts", 0) >= replied}
    if "permission" in events:
        ts = events["permission"]["ts"]
        tool = next((p for p in reversed(pending) if (p.get("since") or 0) <= ts), pending[-1] if pending else None)
        what = f" to use {tool['tool']}" + (f": {tool['summary']}" if tool.get("summary") else "") if tool else ""
        return "blocked", f"Waiting for your permission{what}."
    if asking:
        return "blocked", f"Waiting on your answer ({asking[0]['tool']})."
    if "asking" in events:
        return "blocked", "Waiting on your answer to a tool's question."
    if status == "busy" and ("stop" in events or "idle" in events):
        status = "idle"  # the turn ended; the registry hasn't caught up
    if status == "busy":
        stuck = [p for p in pending if p.get("tool") not in LONG_RUNNING_TOOLS and p.get("since") and (now - p["since"]) / 60 >= PERMISSION_MINUTES]
        if stuck:
            return "blocked", f"{stuck[0]['tool']} has been pending {int((now - stuck[0]['since']) / 60)} min. Likely a permission prompt."
        if idle_min is not None and idle_min >= STALL_MINUTES:
            return "stalled", f"Marked busy but no activity for {_fmt_minutes(idle_min)}."
        return "working", "Agent is working."
    # Idle / shell / unknown => it's the user's turn.
    if s.get("interrupted"):
        return "your_turn", "You interrupted the last turn."
    if idle_min is not None and idle_min >= DORMANT_HOURS * 60:
        asks = " Its last message asks you something." if _ends_with_question(s.get("last_assistant") or "") else ""
        return "dormant", f"Untouched for {_fmt_minutes(idle_min)}.{asks}"
    if _ends_with_question(s.get("last_assistant") or ""):
        return "question", "The agent's last message asks you something."
    since = s.get("last_user_ts") or 0
    if any((p.get("ts") or s.get("last_assistant_ts") or 0) >= since for p in s.get("pr_links") or []):
        return "ready", "Turn finished and opened or updated a pull request."
    return "your_turn", "Turn finished. Waiting for your next instruction."


def _fmt_minutes(m: float) -> str:
    if m < 90:
        return f"{int(m)} min"
    if m < 48 * 60:
        return f"{m / 60:.0f} h"
    return f"{m / 1440:.0f} days"


def fingerprint(s: dict) -> str:
    keys = ("state", "last_user", "last_assistant", "pr_links", "process")
    blob = json.dumps({k: s.get(k) for k in keys} | {"pending": [p.get("tool") for p in s.get("pending") or []]}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


WAITING_STATES = ("blocked", "question", "ready", "stalled", "your_turn")


def waiting_since(s: dict) -> float | None:
    """When the session started waiting on you, for states that do; else None.

    Blocked or stalled: since the session went quiet (a permission hook's time when there is one).
    Otherwise since the agent's last message, so a /cost or /compact you ran afterwards doesn't reset it.
    """
    state = s.get("state")
    if state not in WAITING_STATES:
        return None
    if state == "blocked":
        hook = [e.get("ts") or 0 for k, e in (s.get("hook_events") or {}).items() if k in ("permission", "asking")]
        quiet = s.get("last_activity_ts") or 0
        return max([t for t in hook if t >= quiet] or [quiet]) or None
    if state == "stalled":
        return s.get("last_activity_ts") or None
    return s.get("last_assistant_ts") or s.get("last_activity_ts") or None


def _display_name(s: dict, e: dict) -> str:
    """Short callsign: the session's title (your /rename, desktop, thread or AI title), else its registry or
    entry name, else project + id."""
    for cand in (s.get("title"), s.get("name") if s.get("name") != s.get("session_id") else None, e.get("name")):
        if cand:
            cand = re.sub(r"\s+", " ", str(cand)).strip()
            return cand if len(cand) <= 40 else cand[:39].rstrip() + "…"
    project = os.path.basename((s.get("cwd") or "").rstrip("/")) or s["kind"]
    return f"{project}-{str(s.get('session_id') or e.get('id') or '')[:4]}"


def collect(entries: list[dict], exclude_prompts: list[str] | None = None, cache=None) -> list[dict]:
    """Facts and state per entry. Pass a factcache.FactCache to skip re-reading unchanged files (then save it)."""
    import fnmatch
    import sources
    now = _now()
    registry = _claude_registry()
    index = _codex_index()
    rollouts = sources.codex_rollouts(CODEX_DIR) if any((e.get("kind") or "").lower() == "codex" for e in entries) else []
    exclude_prompts = sources.DEFAULT_EXCLUDE_PROMPTS if exclude_prompts is None else exclude_prompts
    out = []
    for e in entries:
        kind = (e.get("kind") or "claude").lower()
        try:
            if kind == "codex":
                s = collect_codex(e, index, cache, rollouts)
            elif kind == "claude":
                s = collect_claude(e, registry, cache)
            elif kind == "air":
                s = {"kind": "air", "key": f"air:{e['id']}", "name": e.get("name"), "session_id": e["id"], **e["facts"]}
            elif e.get("path"):
                s = {"kind": kind, "key": f"{kind}:{e['id']}", "name": None, "session_id": e["id"],
                     **sources.read_file_session(e, cache)}
                first = (s.pop("first_user", None) or "").strip()
                if first and any(fnmatch.fnmatch(first, p) for p in exclude_prompts):
                    continue  # IDE helper call (e.g. commit-message generation), not a working session
                if not s.get("last_user") and not s.get("last_assistant"):
                    continue  # empty session shell
            else:
                continue
            s["app"] = e.get("app") or kind
            s["pinned"] = bool(e.get("pinned"))
            s["name"] = _display_name(s, e)
        except Exception as exc:  # one broken session must not break the run
            s = {"kind": kind, "key": f"{kind}:{e.get('id') or e.get('name')}", "name": e.get("name") or e.get("id"),
                 "found": False, "error": repr(exc), "app": e.get("app") or kind}
        s["state"], s["reason"] = classify(s, now)
        s["waiting_since"] = waiting_since(s)
        s["fingerprint"] = fingerprint(s)
        for k in ("last_user", "last_assistant"):
            s[k] = (_tail_clip if k == "last_assistant" else _clip)(s.get(k))
        out.append(s)
    out.sort(key=lambda s: (STATE_ORDER.get(s["state"], 99), -(s.get("last_activity_ts") or 0)))
    return out


if __name__ == "__main__":
    import sys
    import tomllib
    cfg = tomllib.load(open(sys.argv[1] if len(sys.argv) > 1 else "sessions.toml", "rb"))
    print(json.dumps(collect(cfg.get("session", [])), indent=2, default=str))
