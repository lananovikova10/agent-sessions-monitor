"""Checks run on every developer change before it is pushed to the public repo.

- Protected paths: developer agents may not edit the loop's own guard rails (loop/, CI, launchd scripts).
- Private data: real session names, project folders and the home path come from the monitor's own
  snapshot (state/latest.json). None of them may appear in added lines, commit messages or PR text.
  The term list is built at run time and never written to the repo.
"""
from __future__ import annotations

import json
import os
import re
import subprocess

GENERIC = {"claude", "codex", "cursor", "gemini", "junie", "factory", "agent", "session", "sessions", "monitor"}


def private_terms(root: str) -> list[str]:
    """Session names, titles and project folder names from the latest snapshot, minus ones already public."""
    try:
        with open(os.path.join(root, "state", "latest.json")) as fh:
            sessions = json.load(fh).get("sessions", [])
    except (OSError, json.JSONDecodeError):
        sessions = []
    repo_name = os.path.basename(root.rstrip("/"))
    terms = {os.path.expanduser("~")}
    for s in sessions:
        for v in (s.get("name"), s.get("title"), os.path.basename((s.get("cwd") or "").rstrip("/"))):
            v = re.sub(r"\s+", " ", str(v or "")).strip().rstrip("…")
            if len(v) >= 6 and v.lower() not in GENERIC and not v.startswith(repo_name):
                terms.add(v)
    public = _tracked_text(root)
    return sorted(t for t in terms if t.lower() not in public)


def _tracked_text(root: str) -> str:
    """Everything already in origin/main, lower-cased: terms there are public already."""
    try:
        files = subprocess.run(["git", "ls-tree", "-r", "--name-only", "origin/main"], cwd=root,
                               capture_output=True, text=True, check=True).stdout.split()
        parts = [subprocess.run(["git", "show", f"origin/main:{f}"], cwd=root, capture_output=True,
                                text=True).stdout for f in files]
        return "\n".join(parts).lower()
    except (OSError, subprocess.CalledProcessError):
        return ""


def added_text(worktree: str) -> str:
    diff = subprocess.run(["git", "diff", "-U0", "origin/main...HEAD"], cwd=worktree, capture_output=True,
                          text=True).stdout
    added = [ln[1:] for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
    msgs = subprocess.run(["git", "log", "--format=%B", "origin/main..HEAD"], cwd=worktree, capture_output=True,
                          text=True).stdout
    return "\n".join(added) + "\n" + msgs


def find_private(text: str, terms: list[str]) -> list[str]:
    low = text.lower()
    return [t for t in terms if t.lower() in low]


def protected_changes(files: list[str], protected: list[str]) -> list[str]:
    return [f for f in files if any(f == p or (p.endswith("/") and f.startswith(p)) for p in protected)]


def check(worktree: str, root: str, files: list[str], protected: list[str], extra_text: str = "",
          rewrite_base: str = "origin/main") -> list[str]:
    """Problems that block a push, phrased as instructions for the developer agent."""
    problems = []
    bad = protected_changes(files, protected)
    if bad:
        problems.append("These paths are off limits for the improvement loop; revert your changes to them: "
                        + ", ".join(bad))
    leaks = find_private(added_text(worktree) + "\n" + extra_text, private_terms(root))
    if leaks:
        problems.append(f"{len(leaks)} real session or project names, or the home folder path, appear in your "
                        "added lines or commit messages. This repo is public: replace them with made-up examples "
                        f"and redo your unpushed commits (git reset --soft {rewrite_base}, then commit again; pushed "
                        "commits can't be rewritten). Matches (do not copy them anywhere): "
                        + "; ".join(leaks[:20]))
    return problems
