"""Put you back in a session with one click from the menu bar.

  - a session with a web page (Air cloud tasks) opens that page;
  - a Claude Code session whose process still runs is shown where it runs: the Terminal or iTerm tab that owns its
    terminal, or its app (Claude desktop, VS Code). A second copy is never started next to a running one;
  - any other session with a resume command gets a new Terminal or iTerm window running that command, which
    already changes to the session's folder.

It only opens windows and selects tabs: it never types into a running session or changes its files.
"""
from __future__ import annotations

import os
import subprocess

ITERM = "/Applications/iTerm.app"
# Apps that host live Claude Code sessions outside a terminal: app label (see sources.CLAUDE_APPS) -> macOS app.
HOST_APPS = {"Claude desktop": "Claude", "VS Code": "Visual Studio Code"}

NEW_WINDOW = {
    "Terminal": """on run argv
tell application "Terminal"
  activate
  do script (item 1 of argv)
end tell
end run""",
    "iTerm": """on run argv
tell application "iTerm"
  activate
  set w to (create window with default profile)
  tell current session of w to write text (item 1 of argv)
end tell
end run""",
}
FOCUS_TAB = {
    "Terminal": """on run argv
if application "Terminal" is not running then return "no"
tell application "Terminal"
  repeat with w in windows
    repeat with t in tabs of w
      if tty of t is (item 1 of argv) then
        set selected of t to true
        set index of w to 1
        activate
        return "yes"
      end if
    end repeat
  end repeat
end tell
return "no"
end run""",
    "iTerm": """on run argv
if application "iTerm" is not running then return "no"
tell application "iTerm"
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        if tty of s is (item 1 of argv) then
          select w
          select t
          select s
          activate
          return "yes"
        end if
      end repeat
    end repeat
  end repeat
end tell
return "no"
end run""",
}
NOTIFY = """on run argv
display notification (item 2 of argv) with title (item 1 of argv)
end run"""


def web_url(s: dict) -> str | None:
    url = str(s.get("web_url") or "")
    return url if url.startswith(("https://", "http://")) else None


def plan(s: dict) -> str | None:
    """How a session opens: "web", "show" (it runs; show where), "terminal" (new window), or None."""
    if web_url(s):
        return "web"
    if s.get("kind") == "claude" and s.get("process") == "running":
        return "show"
    return "terminal" if s.get("resume_cmd") else None


LABEL = {"web": "Open its web page", "show": "Show the running session", "terminal": "Open in a new terminal window"}


def terminal_app(setting: str | None = None) -> str:
    """"iTerm" or "Terminal": the `terminal` setting in sessions.toml, else iTerm when it is installed."""
    if setting in NEW_WINDOW:
        return setting
    return "iTerm" if os.path.isdir(ITERM) else "Terminal"


def _osascript(script: str, *args: str) -> str:
    """Arguments go in as argv, never into the script text, so nothing in them is run as AppleScript."""
    proc = subprocess.run(["osascript", "-e", script, "--", *args], capture_output=True, text=True, timeout=30)
    return proc.stdout.strip()


def tty_of(pid: int | None) -> str | None:
    if not pid:
        return None
    try:
        out = subprocess.run(["ps", "-o", "tty=", "-p", str(int(pid))], capture_output=True, text=True,
                             timeout=10).stdout.strip()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return f"/dev/{out}" if out and "?" not in out else None


def show_running(s: dict) -> bool:
    """Bring the tab or app a running session lives in to the front. False when it can't be found."""
    tty = tty_of(s.get("pid"))
    if tty:
        apps = ["Terminal"] + (["iTerm"] if os.path.isdir(ITERM) else [])  # a script naming a missing app asks for it
        if any(_osascript(FOCUS_TAB[app], tty) == "yes" for app in apps):
            return True
    host = HOST_APPS.get(s.get("app") or "")
    if host:
        return subprocess.run(["open", "-a", host], capture_output=True, timeout=30).returncode == 0
    return False


def open_session(s: dict, terminal: str | None = None) -> str | None:
    """Open the session as plan() says. Returns what was done ("web", "show", "terminal") or None."""
    how = plan(s)
    if how == "web":
        subprocess.run(["open", web_url(s)], capture_output=True, timeout=30)
    elif how == "show":
        if not show_running(s):
            _osascript(NOTIFY, "Agent Flight Control Center",
                       f"“{s.get('name')}” is still running in {s.get('app') or 'another app'}, so no second copy "
                       "was opened. Switch to it there.")
            return None
    elif how == "terminal":
        _osascript(NEW_WINDOW[terminal_app(terminal)], s["resume_cmd"])
    return how
