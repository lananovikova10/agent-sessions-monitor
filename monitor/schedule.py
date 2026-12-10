"""When the advice sweep runs: [schedule] in sessions.toml.

Both install.sh (launchd's calendar) and the sweep (the "next sweep" on the page) read it, so they can't disagree:

  [schedule]
  days = ["mon", "tue", "wed", "thu", "fri"]
  first_hour = 9     # first sweep at 09:00
  last_hour = 20     # last sweep at 20:00, one every hour in between

  schedule.py [CONFIG]            print the schedule in words
  schedule.py --launchd [CONFIG]  print launchd's StartCalendarInterval entries (used by install.sh)
A schedule that doesn't parse stops install.sh with the reason; the sweep then uses the default and says so.
"""
from __future__ import annotations

import os
import sys
from typing import NamedTuple

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")  # index = time.struct_time.tm_wday
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class Schedule(NamedTuple):
    hours: range              # sweep hours, e.g. range(9, 21) for 09:00 ... 20:00
    weekdays: frozenset[int]  # 0 = Monday ... 6 = Sunday


DEFAULT = Schedule(range(9, 21), frozenset(range(5)))


def _hour(value, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 23:
        raise ValueError(f"[schedule] {key} must be a whole hour from 0 to 23, not {value!r}")
    return value


def from_config(cfg: dict) -> Schedule:
    """The schedule in sessions.toml (parsed), or the default when there is no [schedule]. Raises ValueError."""
    sec = cfg.get("schedule")
    if sec is None:
        return DEFAULT
    if not isinstance(sec, dict):
        raise ValueError("[schedule] must be a table")
    unknown = set(sec) - {"days", "first_hour", "last_hour"}
    if unknown:
        raise ValueError(f"[schedule] has unknown keys: {', '.join(sorted(unknown))} (use days, first_hour, last_hour)")
    days = sec.get("days", list(DAYS[:5]))
    if not isinstance(days, list) or not days:
        raise ValueError('[schedule] days must be a list such as ["mon", "tue", "wed", "thu", "fri"]')
    names = {**{d: i for i, d in enumerate(DAYS)}, **{n.lower(): i for i, n in enumerate(DAY_NAMES)}}
    weekdays = set()
    for d in days:
        if not isinstance(d, str) or d.strip().lower() not in names:
            raise ValueError(f"[schedule] days: {d!r} isn't a day (use mon, tue, wed, thu, fri, sat, sun)")
        weekdays.add(names[d.strip().lower()])
    first = _hour(sec.get("first_hour", DEFAULT.hours.start), "first_hour")
    last = _hour(sec.get("last_hour", DEFAULT.hours.stop - 1), "last_hour")
    if first > last:
        raise ValueError(f"[schedule] first_hour ({first}) is after last_hour ({last})")
    return Schedule(range(first, last + 1), frozenset(weekdays))


def load(cfg: dict) -> tuple[Schedule, str | None]:
    """(schedule, problem): a broken [schedule] gives the default plus a notice saying why, never a failed sweep."""
    try:
        return from_config(cfg), None
    except ValueError as exc:
        return DEFAULT, f"The schedule in sessions.toml was ignored: {exc}. Using {describe(DEFAULT)}."


def _days_text(weekdays: frozenset[int]) -> str:
    days = sorted(weekdays)
    if len(days) == 7:
        return "every day"
    if len(days) > 2 and days == list(range(days[0], days[-1] + 1)):
        return f"{DAY_NAMES[days[0]]}–{DAY_NAMES[days[-1]]}"
    return ", ".join(DAY_NAMES[d] for d in days)


def describe(s: Schedule) -> str:
    """In words, e.g. "hourly 09:00–20:00, Monday–Friday"."""
    first, last = s.hours.start, s.hours.stop - 1
    when = f"hourly {first:02d}:00–{last:02d}:00" if last > first else f"at {first:02d}:00"
    return f"{when}, {_days_text(s.weekdays)}"


def launchd_entries(s: Schedule) -> list[dict]:
    """StartCalendarInterval entries. launchd counts weekdays from Sunday (0 or 7), Monday = 1."""
    return [{"Weekday": wd + 1, "Hour": h, "Minute": 0} for wd in sorted(s.weekdays) for h in s.hours]


def launchd_xml(s: Schedule) -> str:
    return "\n".join(f"    <dict><key>Weekday</key><integer>{e['Weekday']}</integer><key>Hour</key><integer>{e['Hour']}"
                     f"</integer><key>Minute</key><integer>0</integer></dict>" for e in launchd_entries(s))


def main(argv: list[str]) -> int:
    import tomllib
    args = [a for a in argv if a != "--launchd"]
    path = args[0] if args else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sessions.toml")
    try:
        with open(path, "rb") as fh:
            s = from_config(tomllib.load(fh))
    except (OSError, tomllib.TOMLDecodeError, ValueError) as exc:
        print(f"{path}: {exc}", file=sys.stderr)
        return 1
    print(launchd_xml(s) if "--launchd" in argv else describe(s))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
