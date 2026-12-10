"""One monitor check: collect -> advise -> render. Started hourly by launchd, or by hand via ./run.sh."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import time
import tomllib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import advise as advise_mod  # noqa: E402
import collect as collect_mod  # noqa: E402
import dismiss as dismiss_mod  # noqa: E402
import factcache  # noqa: E402
import render as render_mod  # noqa: E402
import schedule as schedule_mod  # noqa: E402
import sources as sources_mod  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.path.join(ROOT, "state")
DASHBOARD = os.path.join(ROOT, "dashboard", "index.html")


def _load_json(path: str, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return default


def _save_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=2, default=str, ensure_ascii=False)
    os.replace(tmp, path)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=os.path.join(ROOT, "sessions.toml"))
    ap.add_argument("--no-ai", action="store_true", help="skip the advice step (states only)")
    ap.add_argument("--force", action="store_true", help="regenerate advice for every session")
    args = ap.parse_args()

    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(DASHBOARD), exist_ok=True)
    lock = open(os.path.join(STATE_DIR, "run.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another check is already running; skipping.")
        return 0

    started = time.time()
    with open(args.config, "rb") as fh:
        cfg = tomllib.load(fh)
    settings = cfg.get("monitor", {})
    # The same [schedule] launchd got from install.sh, for the page's "next sweep".
    sched, sched_problem = schedule_mod.load(cfg)
    facts = factcache.FactCache(os.path.join(STATE_DIR, "facts.json"))
    entries, notices = sources_mod.discover(cfg, facts)
    sessions = collect_mod.collect(entries, cfg.get("discover", {}).get("exclude_prompts"), facts)
    facts.save()
    notices += [n for n in (collect_mod.unreadable_notice(sessions), sched_problem) if n]

    # Remember when each session first appeared, so new arrivals get flagged on the page.
    seen_path = os.path.join(STATE_DIR, "seen.json")
    seen = _load_json(seen_path, {})
    first_run = not seen
    for s in sessions:
        seen.setdefault(s["key"], 0 if first_run else started)  # 0 = already there when monitoring began
        s["first_seen"] = seen[s["key"]] or None
        s["is_new"] = bool(seen[s["key"]]) and started - seen[s["key"]] < 3600 * 1.5
    _save_json(seen_path, seen)
    # Snoozed, done and muted sessions (from the menu bar) don't count as needing you while that holds.
    dismiss_mod.apply(sessions, dismiss_mod.load(os.path.join(STATE_DIR, "dismissed.json")), started)

    cache_path = os.path.join(STATE_DIR, "advice.json")
    cache = {} if args.force else _load_json(cache_path, {})
    error = None
    if args.no_ai:
        advice = {k: v for k, v in cache.items()}
        cost = {"skipped": True}  # the footer says so instead of showing no cost
    else:
        advice, error, cost = advise_mod.advise(sessions, cache, **advise_mod.options(settings))
        advise_mod.save_cache(cache_path, advice)

    # The first sweep shows what each source found, until the next sweep replaces it.
    first_report = sources_mod.source_report(cfg, sessions, notices) if first_run else None
    _save_json(os.path.join(STATE_DIR, "latest.json"),
               {"checked_at": started, "error": error, "advice_cost": cost, "notices": notices, "sessions": sessions,
                "advice": advice, "first_run": first_report})
    render_mod.render(sessions, advice, DASHBOARD, error=error, notices=notices, checked_at=started,
                      next_at=render_mod.next_check(started, sched.hours, sched.weekdays), theme_name=settings.get("theme"),
                      advice_cost=cost, schedule_text=schedule_mod.describe(sched), first_run=first_report)

    needs = [s["name"] for s in sessions if render_mod.needs_you(s, advice.get(s["key"], {}))]
    new = [s["name"] for s in sessions if s.get("is_new")]
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} checked {len(sessions)} sessions in {time.time() - started:.0f}s; "
          f"new: {', '.join(new) or 'none'}; "
          f"needs you: {', '.join(needs) or 'none'}" + (f"; {render_mod.cost_text(cost)}" if cost else "")
          + (f"; advice error: {error}" if error else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
