"""Snooze, done and mute: your own dismissals of sessions that are flagged as needing you.

Kept only in state/dismissed.json; sessions and their files are never touched. A dismissed session doesn't count as
needing you while its dismissal holds:
  1h, tomorrow   snoozed until a time (tomorrow: 09:00 the next day)
  change, done   until the session's fingerprint changes (new activity, a new state, a new pending tool)
  mute           every session with this kind and name, so every run of a recurring automation, until undone
"""
from __future__ import annotations

import json
import os
import time

ACTIONS = ("1h", "tomorrow", "change", "done", "mute")
MORNING_HOUR = 9


def load(path: str) -> dict:
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        data = {}
    data = data if isinstance(data, dict) else {}
    return {"sessions": dict(data.get("sessions") or {}), "muted": dict(data.get("muted") or {})}


def save(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def mute_key(s: dict) -> str:
    """Runs of a recurring automation share their kind and name, not their key."""
    return f"{s.get('kind')}:{s.get('name')}"


def tomorrow_morning(now: float, hour: int = MORNING_HOUR) -> float:
    t = time.localtime(now)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday + 1, hour, 0, 0, 0, 0, -1))


def entry_for(s: dict, data: dict, now: float) -> dict | None:
    """The dismissal that holds for this session now ({"how", "label"}), or None."""
    if mute_key(s) in data["muted"]:
        return {"how": "mute", "label": "Muted automation"}
    d = data["sessions"].get(s["key"])
    if not isinstance(d, dict):
        return None
    if d.get("until"):
        if now < d["until"]:
            return {"how": d.get("how") or "1h",
                    "label": f"Snoozed until {time.strftime('%a %H:%M', time.localtime(d['until']))}"}
        return None
    if d.get("fingerprint") and d["fingerprint"] == s.get("fingerprint"):
        if d.get("how") == "done":
            return {"how": "done", "label": "Done · back on new activity"}
        return {"how": "change", "label": "Snoozed until it changes"}
    return None


def apply(sessions: list[dict], data: dict, now: float) -> None:
    """Mark each session with the dismissal that holds for it (s["dismissed"]), or clear an old mark."""
    for s in sessions:
        d = entry_for(s, data, now)
        if d:
            s["dismissed"] = d
        else:
            s.pop("dismissed", None)


def prune(data: dict, now: float, sessions: list[dict] | None = None) -> None:
    """Drop snoozes that ran out, and done/change entries whose session has moved on."""
    current = {s["key"]: s.get("fingerprint") for s in sessions or []}
    for key, d in list(data["sessions"].items()):
        if not isinstance(d, dict):
            del data["sessions"][key]
        elif d.get("until") and now >= d["until"]:
            del data["sessions"][key]
        elif d.get("fingerprint") and key in current and current[key] != d["fingerprint"]:
            del data["sessions"][key]


def dismiss(path: str, s: dict, how: str, now: float, fingerprint: str | None = None,
            sessions: list[dict] | None = None) -> dict:
    """Record a dismissal. fingerprint: the facts the user saw when they clicked (default: the session's now)."""
    if how not in ACTIONS:
        raise ValueError(f"unknown dismissal: {how}")
    data = load(path)
    prune(data, now, sessions)
    if how == "mute":
        data["muted"][mute_key(s)] = {"name": s.get("name"), "kind": s.get("kind"), "at": now}
    else:
        entry = {"how": how, "name": s.get("name"), "at": now}
        if how == "1h":
            entry["until"] = now + 3600
        elif how == "tomorrow":
            entry["until"] = tomorrow_morning(now)
        else:
            entry["fingerprint"] = fingerprint or s.get("fingerprint")
        data["sessions"][s["key"]] = entry
    save(path, data)
    return data


def undo(path: str, s: dict) -> dict:
    """Bring a session back: drop its snooze or done mark, and unmute its name."""
    data = load(path)
    data["sessions"].pop(s["key"], None)
    data["muted"].pop(mute_key(s), None)
    save(path, data)
    return data
