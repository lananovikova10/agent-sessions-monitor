"""Bug hunter support: build the dashboard and menu bar output to test, serve them on localhost, and give the
bug hunter agent its own headless, isolated browser (Playwright MCP) that can only reach that server.

PR mode:      the branch build (worktree code, live session data, cached advice) next to the live build.
Release mode: the live build after a release.
Screenshots stay on this Mac and in Linear (private); they are never posted to the public repo.
"""
from __future__ import annotations

import functools
import http.server
import json
import os
import shutil
import subprocess
import threading
import time

BROWSER = "afcc-browser"
BROWSER_TOOLS = [f"mcp__{BROWSER}__{t}" for t in (
    "browser_navigate", "browser_navigate_back", "browser_snapshot", "browser_take_screenshot", "browser_click",
    "browser_hover", "browser_press_key", "browser_resize", "browser_wait_for", "browser_console_messages",
    "browser_evaluate", "browser_tabs", "browser_close", "browser_handle_dialog")]
UI_PATHS = ("monitor/", "run.sh", "menubar/", "install-menubar.sh", "sessions.toml")


def touches_ui(files: list[str]) -> bool:
    return any(f.startswith(UI_PATHS) or f in UI_PATHS for f in files)


def _python() -> str:
    return shutil.which("python3") or "/opt/homebrew/bin/python3"


def build(code_root: str, data_root: str, out: str, name: str) -> dict:
    """Render the dashboard and menu bar text with the code in `code_root`, using the advice cache and
    'seen' list from `data_root`, into out/site/<name>/ and out/menubar-<name>.txt."""
    if os.path.realpath(code_root) != os.path.realpath(data_root):
        os.makedirs(os.path.join(code_root, "state"), exist_ok=True)
        for f in ("advice.json", "seen.json"):
            src = os.path.join(data_root, "state", f)
            if os.path.exists(src):
                shutil.copy(src, os.path.join(code_root, "state", f))
    res = {}
    sweep = subprocess.run([_python(), "-I", "monitor/run.py", "--no-ai"], cwd=code_root, capture_output=True,
                           text=True, timeout=300)
    res["sweep"] = {"exit": sweep.returncode, "output": (sweep.stdout + sweep.stderr)[-2000:]}
    menu = subprocess.run([_python(), "-I", "monitor/menubar.py"], cwd=code_root, capture_output=True, text=True,
                          timeout=120)
    menu_path = os.path.join(out, f"menubar-{name}.txt")
    with open(menu_path, "w") as fh:
        fh.write(menu.stdout + (f"\n--- stderr ---\n{menu.stderr}" if menu.stderr else ""))
    res["menubar"] = {"exit": menu.returncode, "file": menu_path}
    site = os.path.join(out, "site", name)
    os.makedirs(site, exist_ok=True)
    page = os.path.join(code_root, "dashboard", "index.html")
    if os.path.exists(page):
        shutil.copy(page, os.path.join(site, "index.html"))
    res["page"] = os.path.exists(os.path.join(site, "index.html"))
    return res


class Server:
    """Static server for out/site on 127.0.0.1 with a free port."""

    def __init__(self, root: str):
        handler = functools.partial(_QuietHandler, directory=root)
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def mcp_config(out: str, port: int, package: str) -> str:
    """A Playwright MCP server just for this run: headless, in-memory profile, local origin only."""
    shots = os.path.join(out, "shots")
    os.makedirs(shots, exist_ok=True)
    origins = f"http://127.0.0.1:{port};https://fonts.googleapis.com;https://fonts.gstatic.com"
    cfg = {"mcpServers": {BROWSER: {"command": "npx", "args": [
        "-y", package, "--headless", "--isolated", "--ignore-roots", "--output-dir", shots, "--allowed-origins", origins,
        "--viewport-size", "1280,900", "--grant-permissions", "clipboard-read", "clipboard-write"]}}}
    path = os.path.join(out, "mcp.json")
    with open(path, "w") as fh:
        json.dump(cfg, fh, indent=1)
    return path


def new_run_dir(state_dir: str, label: str) -> str:
    out = os.path.join(state_dir, "bughunt", f"{label}-{time.strftime('%Y%m%d-%H%M%S')}")
    os.makedirs(out, exist_ok=True)
    return out


def screenshot_files(out: str) -> list[str]:
    shots = os.path.join(out, "shots")
    return sorted(os.path.join(shots, f) for f in os.listdir(shots)
                  if f.lower().endswith((".png", ".jpg", ".jpeg"))) if os.path.isdir(shots) else []


def resolve_shot(out: str, name: str | None) -> str | None:
    """Map a screenshot name the agent reported to a real file inside this run's folder (never outside it)."""
    if not name:
        return None
    base = os.path.basename(name)
    for f in screenshot_files(out):
        if os.path.basename(f) == base:
            return f
    return None
