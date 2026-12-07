"""Agent calls: headless `claude -p` with a role prompt, a tool allowlist, a budget and structured output.

Agents never get GitHub or push rights. The orchestrator does every git push, PR, review post, merge and
release itself, so the limits (concurrency, rounds, green CI before merge) are enforced in code.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid

PROMPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts")

LINEAR_READ = ["mcp__linear-server__list_issues", "mcp__linear-server__get_issue", "mcp__linear-server__list_comments",
               "mcp__linear-server__list_issue_labels", "mcp__linear-server__list_issue_statuses"]
LINEAR_WRITE = ["mcp__linear-server__save_issue", "mcp__linear-server__save_comment",
                "mcp__linear-server__create_issue_label", "mcp__linear-server__save_issue_label"]
LINEAR_UPLOAD = ["mcp__linear-server__prepare_file_upload"]

# Developer: edit files, run tests, commit. No push, no network, no shell beyond these commands.
DEV_TOOLS = ["Read", "Edit", "Write", "Glob", "Grep",
             "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)", "Bash(git add:*)",
             "Bash(git commit:*)", "Bash(git reset --soft:*)", "Bash(git restore:*)", "Bash(git rm:*)", "Bash(git mv:*)", "Bash(git merge:*)",
             "Bash(python3 -I -m unittest:*)", "Bash(python3 -m unittest:*)", "Bash(python3 -I -m compileall:*)",
             "Bash(python3 -m compileall:*)", "Bash(ls:*)"]
# Reviewer: read-only.
REVIEW_TOOLS = ["Read", "Glob", "Grep", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
                "Bash(python3 -I -m unittest:*)", "Bash(ls:*)"]


class AgentError(RuntimeError):
    pass


def prompt(name: str) -> str:
    with open(os.path.join(PROMPTS, f"{name}.md")) as fh:
        return fh.read()


def run(role: str, task: str, *, cwd: str, model: str, budget: float, timeout_min: float, tools: list[str],
        schema: dict, mcp: bool = False, mcp_config: str | None = None, resume: str | None = None,
        log=None) -> tuple[dict, str, float]:
    """Run one agent turn. Returns (structured output, session id, cost in USD)."""
    exe = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
    session = resume or str(uuid.uuid4())
    cmd = [exe, "-p", "--model", model, "--permission-mode", "dontAsk", "--output-format", "json",
           "--max-budget-usd", str(budget), "--json-schema", json.dumps(schema),
           "--append-system-prompt", prompt(role)]
    cmd += ["--resume", session] if resume else ["--session-id", session]
    if mcp_config:
        cmd += ["--mcp-config", mcp_config]
    elif not mcp:
        cmd.append("--strict-mcp-config")  # no --mcp-config given -> no MCP servers at all
    cmd += ["--allowedTools", *tools]      # variadic: keep last; the task goes in on stdin
    if log:
        log.info("agent %s (%s) starts in %s%s", role, model, cwd, f", resuming {session}" if resume else "")
    try:
        proc = subprocess.run(cmd, input=task, capture_output=True, text=True, cwd=cwd, timeout=timeout_min * 60)
    except subprocess.TimeoutExpired as exc:
        raise AgentError(f"{role} agent ran out of its {timeout_min}-minute time limit") from exc
    try:
        env = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AgentError(f"{role} agent exited {proc.returncode}: {(proc.stderr or proc.stdout)[:500]}") from exc
    cost = float(env.get("total_cost_usd") or 0)
    out = env.get("structured_output")
    if env.get("is_error") or not isinstance(out, dict):
        raise AgentError(f"{role} agent failed ({env.get('subtype')}): {str(env.get('result'))[:500]}")
    if log:
        denied = [d.get("tool_name", "?") if isinstance(d, dict) else str(d) for d in env.get("permission_denials") or []]
        log.info("agent %s done in %.0fs, $%.2f, %d denied tool calls%s", role, (env.get("duration_ms") or 0) / 1000,
                 cost, len(denied), f" ({', '.join(denied)})" if denied else "")
    return out, env.get("session_id") or session, cost


# --------------------------------------------------------------------------- output schemas

COORDINATOR_SCHEMA = {
    "type": "object", "required": ["candidates", "skip", "created", "rollback_release", "notes"],
    "properties": {
        "candidates": {"type": "array", "items": {
            "type": "object", "required": ["id", "title", "status", "priority", "labels"],
            "properties": {"id": {"type": "string"}, "title": {"type": "string"}, "status": {"type": "string"},
                           "priority": {"type": "integer"}, "labels": {"type": "array", "items": {"type": "string"}},
                           "created_at": {"type": "string"},
                           "blocked_by": {"type": "array", "items": {"type": "string"}}}}},
        "skip": {"type": "array", "items": {"type": "object", "required": ["id", "reason"],
                                            "properties": {"id": {"type": "string"}, "reason": {"type": "string"}}}},
        "created": {"type": "array", "items": {"type": "object", "required": ["id", "title"],
                                               "properties": {"id": {"type": "string"}, "title": {"type": "string"},
                                                              "why": {"type": "string"}}}},
        "rollback_release": {"type": ["string", "null"]},
        "notes": {"type": "string"},
    },
}

CLERK_SCHEMA = {
    "type": "object", "required": ["ok", "tickets"],
    "properties": {
        "ok": {"type": "boolean"},
        "tickets": {"type": "array", "items": {
            "type": "object", "required": ["id", "title", "description", "url"],
            "properties": {"id": {"type": "string"}, "title": {"type": "string"},
                           "description": {"type": "string"}, "url": {"type": "string"}}}},
        "error": {"type": "string"},
    },
}

DEVELOPER_SCHEMA = {
    "type": "object", "required": ["status", "summary", "pr_title", "changes", "tests"],
    "properties": {
        "status": {"enum": ["done", "blocked"]},
        "summary": {"type": "string"},
        "pr_title": {"type": "string"},
        "changes": {"type": "array", "items": {"type": "string"}},
        "tests": {"type": "array", "items": {"type": "string"}},
        "blocked_reason": {"type": "string"},
        "notes_for_reviewer": {"type": "string"},
    },
}

REVIEWER_SCHEMA = {
    "type": "object", "required": ["verdict", "summary", "comments"],
    "properties": {
        "verdict": {"enum": ["approve", "request_changes"]},
        "summary": {"type": "string"},
        "comments": {"type": "array", "items": {
            "type": "object", "required": ["path", "line", "severity", "body"],
            "properties": {"path": {"type": "string"}, "line": {"type": "integer"},
                           "severity": {"enum": ["must", "should", "nit"]}, "body": {"type": "string"}}}},
    },
}

POSTRELEASE_SCHEMA = {
    "type": "object", "required": ["action", "reason", "created"],
    "properties": {
        "action": {"enum": ["ok", "ticket", "rollback"]},
        "reason": {"type": "string"},
        "created": {"type": "array", "items": {"type": "object", "required": ["id", "title"],
                                               "properties": {"id": {"type": "string"}, "title": {"type": "string"}}}},
    },
}

BUGHUNT_SCHEMA = {
    "type": "object", "required": ["summary", "scenarios", "regressions", "reported"],
    "properties": {
        "summary": {"type": "string"},
        "scenarios": {"type": "array", "items": {
            "type": "object", "required": ["name", "result"],
            "properties": {"name": {"type": "string"}, "result": {"enum": ["pass", "fail", "skip"]},
                           "note": {"type": "string"}}}},
        "regressions": {"type": "array", "items": {
            "type": "object", "required": ["title", "severity", "steps", "expected", "actual"],
            "properties": {"title": {"type": "string"}, "severity": {"enum": ["high", "medium", "low"]},
                           "where": {"type": "string"}, "steps": {"type": "string"}, "expected": {"type": "string"},
                           "actual": {"type": "string"}, "screenshot": {"type": "string"}}}},
        "reported": {"type": "array", "items": {
            "type": "object", "required": ["id", "title"],
            "properties": {"id": {"type": "string"}, "title": {"type": "string"},
                           "screenshot": {"type": "string"}}}},
    },
}
