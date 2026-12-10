"""./afcc doctor: check the setup and say exactly what to fix.

Checks the Python the scripts use (and whether it reads compressed Codex logs), sessions.toml and its [schedule],
the launchd job and the menu bar plugin, the `claude` CLI and its sign-in, the Air CLI sign-in, and what each
source finds. Read-only like the rest of the monitor: it reads sessions the way a sweep does, asks
`claude auth status` and `aircli` (no model call), and writes nothing. Exits 1 when something needs fixing.
"""
from __future__ import annotations

import getpass
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tomllib
from typing import NamedTuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect  # noqa: E402
import factcache  # noqa: E402
import schedule  # noqa: E402
import sources  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIN_PYTHON = (3, 11)  # tomllib
INSTALL_PYTHON = "`brew install python@3.14`, `pyenv install 3.14` or `uv python install 3.14`"
OK, SKIP, WARN, FIX = "ok", "--", "warn", "FIX"


class Check(NamedTuple):
    status: str     # OK, SKIP, WARN or FIX
    title: str      # what was found
    fix: str = ""   # what to do about it


def _v(version) -> str:
    return f"{version[0]}.{version[1]}"


def check_python(version=None, exe: str | None = None, zstd: bool | None = None) -> list[Check]:
    """The Python in use. Whether its lack of zstd matters is judged with the sessions (check_compressed)."""
    version = version or sys.version_info
    exe = exe or sys.executable
    zstd = factcache.zstd_available() if zstd is None else zstd
    if tuple(version[:2]) < MIN_PYTHON:
        return [Check(FIX, f"Python {_v(version)} at {exe} is too old: the monitor needs {_v(MIN_PYTHON)} or newer",
                      f"Install a newer one ({INSTALL_PYTHON}) and run it through ./afcc, which picks the newest.")]
    return [Check(OK, f"Python {_v(version)} at {exe}")] + (
        [Check(OK, "Compressed Codex logs (.zst) can be read")] if zstd else [])


def check_compressed(sessions: list[dict], zstd: bool | None = None, version=None,
                     compressed: int | None = None) -> list[Check]:
    """FIX only for sessions a sweep shows as "Can't read" for want of zstd; compressed logs outside the window
    (archived or old) are only mentioned. compressed: how many .zst rollouts exist at all (default: counted)."""
    version = version or sys.version_info
    if factcache.zstd_available() if zstd is None else zstd:
        return []
    n = sum(1 for s in sessions if s.get("unreadable") == "zstd")
    if n:
        return [Check(FIX, f"{n} Codex session{'s' if n != 1 else ''} show{'s' if n == 1 else ''} as \"Can't read\": "
                           f"{'its log is' if n == 1 else 'their logs are'} compressed (.zst), which Python "
                           f"{_v(version)} can't read",
                      f"Install Python {_v(factcache.ZSTD_PYTHON)} or newer ({INSTALL_PYTHON}). ./afcc and the "
                      "scheduled sweep pick the newest Python they find; `./afcc python` shows which.")]
    if compressed is None:
        compressed = sum(1 for p in sources.codex_rollouts() if p.endswith(".zst"))
    need = f"Python {_v(factcache.ZSTD_PYTHON)}"
    if compressed:
        return [Check(SKIP, f"{compressed} older compressed Codex log{'s' if compressed != 1 else ''} (.zst) that sweeps "
                            f"don't show (archived or older): reading them would need {need}")]
    return [Check(SKIP, f"No compressed Codex logs (reading them would need {need})")]


def check_config(path: str) -> tuple[dict | None, list[Check]]:
    try:
        with open(path, "rb") as fh:
            cfg = tomllib.load(fh)
    except OSError as exc:
        return None, [Check(FIX, f"Can't open {path}: {exc.strerror}", "Restore sessions.toml from the repository.")]
    except tomllib.TOMLDecodeError as exc:
        return None, [Check(FIX, f"sessions.toml doesn't parse: {exc}", "Fix that line in sessions.toml.")]
    try:
        sched = schedule.from_config(cfg)
    except ValueError as exc:
        return cfg, [Check(OK, "sessions.toml reads fine"),
                     Check(FIX, f"Schedule: {exc}", "Fix [schedule] in sessions.toml, then run ./install.sh.")]
    return cfg, [Check(OK, "sessions.toml reads fine"), Check(OK, f"Schedule: {schedule.describe(sched)}")]


def launchd_label(user: str | None = None) -> str:
    """The job label install.sh uses."""
    return f"com.{re.sub(r'[^a-z0-9]', '-', (user or getpass.getuser()).lower())}.agent-sessions-monitor"


def check_launchd(cfg: dict | None, root: str = ROOT, plist_path: str | None = None) -> list[Check]:
    plist_path = plist_path or os.path.expanduser(f"~/Library/LaunchAgents/{launchd_label()}.plist")
    if not os.path.exists(plist_path):
        return [Check(WARN, "The scheduled sweep isn't installed, so advice comes only from manual runs",
                      "Run ./install.sh.")]
    try:
        with open(plist_path, "rb") as fh:
            job = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException) as exc:
        return [Check(WARN, f"The launchd job can't be read ({exc.__class__.__name__})", "Run ./install.sh again.")]
    args = job.get("ProgramArguments") or []
    if os.path.join(root, "run.sh") not in args:
        return [Check(WARN, f"The scheduled sweep runs another copy of the monitor ({' '.join(map(str, args))})",
                      "Run ./install.sh from this folder to point it here.")]
    try:
        sched = schedule.from_config(cfg or {})
    except ValueError:
        return []  # check_config already says what to fix
    if job.get("StartCalendarInterval") != schedule.launchd_entries(sched):
        return [Check(WARN, "The scheduled sweep doesn't follow [schedule] in sessions.toml",
                      "Run ./install.sh to apply it.")]
    return [Check(OK, f"Scheduled sweep installed: {schedule.describe(sched)}")]


def _plugin_dir(run=subprocess.run) -> str:
    try:
        proc = run(["defaults", "read", "com.ameba.SwiftBar", "PluginDirectory"], capture_output=True, text=True,
                   timeout=10)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return os.path.expanduser("~/Library/Application Support/SwiftBar/Plugins")


def check_menubar(plugin_dir: str | None = None) -> list[Check]:
    plugin = os.path.join(plugin_dir or _plugin_dir(), "afcc.1m.sh")
    try:
        with open(plugin) as fh:
            body = fh.read()
    except OSError:
        return [Check(SKIP, "Menu bar plugin not installed (optional: ./install-menubar.sh)")]
    if "find_python.sh" not in body:
        return [Check(FIX, "The menu bar plugin is from an older version, with a fixed Python path",
                      "Run ./install-menubar.sh again.")]
    return [Check(OK, "Menu bar plugin installed")]


def check_claude(which=shutil.which, run=subprocess.run) -> list[Check]:
    exe = which("claude")
    if not exe:
        return [Check(FIX, "The `claude` CLI isn't on the PATH, so sweeps can't write advice",
                      "Install Claude Code (https://claude.com/claude-code) and sign in, or sweep with "
                      "`./run.sh --no-ai` for states only.")]
    try:
        proc = run([exe, "auth", "status"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [Check(WARN, f"`claude auth status` didn't answer ({exc.__class__.__name__})",
                      "Run `claude auth status` yourself; sign in with `claude auth login` if it says so.")]
    out = (proc.stdout or "").strip()
    try:
        status = json.loads(out)
    except json.JSONDecodeError:
        status = None
    signed_in = status.get("loggedIn") if isinstance(status, dict) else None
    if signed_in is True or (signed_in is None and proc.returncode == 0):
        return [Check(OK, f"`claude` CLI found ({exe}) and signed in")]
    said = re.sub(r"\s+", " ", (proc.stderr or out or "").strip())[:200]
    if signed_in is None and re.search(r"unknown (command|option)|unexpected argument", said, re.I):
        return [Check(WARN, f"This `claude` version can't report its sign-in ({said})",
                      "Update Claude Code (`claude update`), then run ./afcc doctor again.")]
    return [Check(FIX, "`claude` isn't signed in, so sweeps can't write advice" + (f" ({said})" if said else ""),
                  "Run `claude auth login` (or start `claude` and type /login).")]


def check_sources(cfg: dict) -> tuple[list[Check], list[dict]]:
    """Discover and read sessions as a sweep would (without the facts cache, which it would have to write)."""
    entries, notices = sources.discover(cfg)
    sessions = collect.collect(entries, cfg.get("discover", {}).get("exclude_prompts"))
    report = sources.source_report(cfg, sessions, notices)
    air = next(r for r in report if r["source"] == "air")
    checks = check_compressed(sessions)
    if air["status"] == "error":
        fix = ("Run `aircli login`." if "aircli login" in air["detail"] else
               "Check `aircli --json cloud list --all --status` yourself, or turn \"air\" off in [discover] sources.")
        checks.append(Check(FIX, air["detail"], fix))
    elif air["status"] == "missing":
        checks.append(Check(SKIP, "Air CLI not installed (only needed for Air cloud tasks)"))
    elif air["status"] == "ok":
        checks.append(Check(OK, f"Air CLI signed in: {air['detail']}"))
    if not any(r["count"] for r in report):
        days = cfg.get("discover", {}).get("active_days", 3)
        checks.append(Check(WARN, f"No sessions found running or active in the last {days} days",
                            "Start a session in a supported app, or raise active_days in [discover] in sessions.toml."))
    return checks, report


def _print(checks: list[Check]) -> None:
    for c in checks:
        print(f"  {c.status:<5} {c.title}")
        if c.fix:
            print(f"        -> {c.fix}")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Check the monitor's setup and say what to fix. Changes nothing.")
    ap.add_argument("--config", default=os.path.join(ROOT, "sessions.toml"))
    args = ap.parse_args(argv)
    print("Agent Flight Control Center: doctor (reads only, changes nothing)\n")
    found: list[Check] = []

    def step(checks: list[Check]) -> None:
        found.extend(checks)
        _print(checks)
    step(check_python())
    cfg, checks = check_config(args.config)
    step(checks)
    step(check_launchd(cfg))
    step(check_menubar())
    step(check_claude())
    if cfg is not None:
        print("  ...   reading sessions from every source (Air can take up to a minute)")
        sys.stdout.flush()
        checks, report = check_sources(cfg)
        step(checks)
        days = cfg.get("discover", {}).get("active_days", 3)
        print(f"\nWhat each source found (running or active in the last {days} days):")
        for r in report:
            print(f"  {r['label']:<14} {r['detail']}")
    fixes = sum(1 for c in found if c.status == FIX)
    warns = sum(1 for c in found if c.status == WARN)
    print("\n" + (f"{fixes} thing{'s' if fixes != 1 else ''} to fix (FIX above)." if fixes else "Nothing to fix.")
          + (f" {warns} warning{'s' if warns != 1 else ''}." if warns else ""))
    return 1 if fixes else 0


if __name__ == "__main__":
    sys.exit(main())
