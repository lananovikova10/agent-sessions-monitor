"""git and GitHub operations the orchestrator does itself (agents never push, open PRs or merge)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time

# Pipelines share one .git: serialize the commands that take repository-wide locks.
_GIT_LOCK = threading.Lock()
_LOCKING = {"fetch", "worktree", "push", "tag", "branch"}


class GitError(RuntimeError):
    pass


# Error text that means "try again later", not "this change is wrong".
TRANSIENT = ("could not resolve host", "unable to access", "connection reset", "connection refused", "timed out",
             "temporary failure", "network is unreachable", "tls", "ssl", "http 502", "http 503", "http 504",
             "502 bad gateway", "503 service", "rate limit", "api error: 5", "overloaded", "upstream request failed")


def is_transient(text: str) -> bool:
    low = str(text).lower()
    return any(t in low for t in TRANSIENT)


# Irreversible actions the loop must never take, whatever code path asks for them. GitHub rulesets on
# main and release-* tags enforce the same server-side; this is the second line of defence.
FORBIDDEN = [
    (r"^git push\b.*(--force|--force-with-lease|--mirror|\s-f\b|\s\+\S)", "force push (rewrites history)"),
    (r"^git push\b.*(\s|:)(refs/heads/)?main(\s|$)", "push directly to main"),
    (r"^git push\b.*(--delete\b.*(refs/tags/|release-)|\s:(refs/tags/|release-))", "delete a release tag"),
    (r"^git (rebase|filter-branch|filter-repo)\b|^git reset --hard\b|^git commit\b.*--amend|"
     r"^git reflog (expire|delete)\b|^git update-ref -d\b", "rewrite history"),
    (r"^git tag (-d|--delete|-f|--force)\b", "delete or move a tag"),
    (r"^gh repo (delete|archive|rename)\b|^gh repo edit\b.*--visibility", "delete or change the repository"),
    (r"^gh release (delete|delete-asset|edit)\b", "delete or change a release"),
    (r"^gh api\b.*(-X\s*|--method[\s=]+)DELETE\b", "DELETE through the GitHub API"),
    (r"^gh api\b.*(/rulesets|/protection)", "change the repository's guard rails"),
    (r"^gh pr merge\b", "merge a PR (GitHub's Auto-merge workflow does that)"),
]


def refuse_forbidden(args: list[str]) -> None:
    cmd = " ".join(args)
    for pattern, what in FORBIDDEN:
        if re.search(pattern, cmd):
            raise GitError(f"refused: {what}: {cmd[:200]}")


def sh(args: list[str], cwd: str, timeout: int = 300, check: bool = True, input: str | None = None,
       retries: int = 3) -> str:
    refuse_forbidden(args)
    for attempt in range(retries):
        proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout, input=input)
        if proc.returncode == 0 or not check:
            return proc.stdout.strip()
        err = (proc.stderr or proc.stdout).strip()
        if attempt < retries - 1 and is_transient(err):
            time.sleep(20 * 3 ** attempt)  # 20 s, then 60 s
            continue
        raise GitError(f"{' '.join(args[:4])} failed ({proc.returncode}): {err[:800]}")
    return ""


def git(cwd: str, *args: str, check: bool = True, timeout: int = 300) -> str:
    if args and args[0] in _LOCKING:
        with _GIT_LOCK:
            return sh(["git", *args], cwd, timeout=timeout, check=check)
    return sh(["git", *args], cwd, timeout=timeout, check=check)


def gh(cwd: str, *args: str, check: bool = True, input: str | None = None, timeout: int = 300) -> str:
    return sh(["gh", *args], cwd, timeout=timeout, check=check, input=input)


# --------------------------------------------------------------------------- worktrees and branches

def ensure_worktree(root: str, path: str, branch: str) -> None:
    if os.path.isdir(path):
        return
    git(root, "fetch", "--quiet", "origin")
    remote = git(root, "ls-remote", "--heads", "origin", branch)
    if remote:
        git(root, "worktree", "add", "-B", branch, path, f"origin/{branch}")
    else:
        git(root, "worktree", "add", "-B", branch, path, "origin/main")


def remove_worktree(root: str, path: str, branch: str) -> None:
    git(root, "worktree", "remove", "--force", path, check=False)
    git(root, "branch", "-D", branch, check=False)
    git(root, "worktree", "prune", check=False)


def head(cwd: str) -> str:
    return git(cwd, "rev-parse", "HEAD")


def commits_ahead(cwd: str) -> int:
    git(cwd, "fetch", "--quiet", "origin")
    return int(git(cwd, "rev-list", "--count", "origin/main..HEAD") or 0)


def commit_leftovers(cwd: str) -> bool:
    """Commit changes the developer left uncommitted. Returns True if it made a commit."""
    if not git(cwd, "status", "--porcelain"):
        return False
    git(cwd, "add", "-A")
    git(cwd, "commit", "-m", "Commit remaining changes from the developer agent")
    return True


def diff_vs_main(cwd: str, limit: int = 60000) -> str:
    d = git(cwd, "diff", "origin/main...HEAD")
    return d if len(d) <= limit else d[:limit] + f"\n… diff truncated ({len(d)} chars total)"


def changed_files(cwd: str) -> list[str]:
    return [x for x in git(cwd, "diff", "--name-only", "origin/main...HEAD").splitlines() if x]


def up_to_date_with_main(cwd: str) -> bool:
    git(cwd, "fetch", "--quiet", "origin")
    return subprocess.run(["git", "merge-base", "--is-ancestor", "origin/main", "HEAD"], cwd=cwd).returncode == 0


def merge_main(cwd: str) -> bool:
    """Merge origin/main into the branch. Returns False (and aborts) on conflicts."""
    proc = subprocess.run(["git", "merge", "--no-edit", "origin/main"], cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        subprocess.run(["git", "merge", "--abort"], cwd=cwd, capture_output=True)
        return False
    return True


def push(cwd: str, branch: str) -> None:
    git(cwd, "push", "--quiet", "-u", "origin", f"HEAD:refs/heads/{branch}", timeout=180)


# --------------------------------------------------------------------------- pull requests

def ensure_label(root: str, repo: str, name: str, color: str, desc: str) -> None:
    gh(root, "label", "create", name, "--repo", repo, "--color", color, "--description", desc, "--force", check=False)


def create_pr(cwd: str, repo: str, branch: str, title: str, body: str) -> int:
    existing = gh(cwd, "pr", "list", "--repo", repo, "--head", branch, "--state", "open", "--json", "number")
    if json.loads(existing or "[]"):
        return json.loads(existing)[0]["number"]
    url = gh(cwd, "pr", "create", "--repo", repo, "--base", "main", "--head", branch, "--title", title,
             "--body-file", "-", input=body)
    return int(url.rstrip("/").rsplit("/", 1)[1])


def pr_state(cwd: str, repo: str, pr: int) -> dict:
    return json.loads(gh(cwd, "pr", "view", str(pr), "--repo", repo, "--json", "state,headRefOid,url,mergeCommit"))


CI_APP = "github-actions"
PASSING = {"success", "neutral", "skipped"}


def ci_verdict(runs: list[dict]) -> str:
    """'pending' | 'pass' | 'fail' for the GitHub Actions check runs of one commit."""
    runs = [r for r in runs if (r.get("app") or {}).get("slug", CI_APP) == CI_APP]
    if not runs or any(r.get("status") != "completed" for r in runs):
        return "pending"
    return "pass" if all(r.get("conclusion") in PASSING for r in runs) else "fail"


def commit_checks(cwd: str, repo: str, sha: str) -> list[dict]:
    out = gh(cwd, "api", f"repos/{repo}/commits/{sha}/check-runs?per_page=100", check=False)
    try:
        return json.loads(out).get("check_runs", []) if out else []
    except json.JSONDecodeError:
        return []


def wait_checks(cwd: str, repo: str, pr: int, sha: str, timeout_min: float, log=None) -> tuple[str, list[dict]]:
    """Wait for CI on exactly this commit (not whatever the PR showed before the last push).
    Returns ("pass" | "fail" | "none" | "timeout", checks)."""
    deadline, started = time.time() + timeout_min * 60, time.time()
    while time.time() < deadline:
        runs = commit_checks(cwd, repo, sha)
        verdict = ci_verdict(runs)
        checks = [{"name": r.get("name"), "bucket": {"pass": "pass", "fail": "fail"}.get(
            "pass" if r.get("conclusion") in PASSING else "fail" if r.get("status") == "completed" else "",
            "pending"), "link": r.get("html_url")} for r in runs]
        if verdict in ("pass", "fail"):
            return verdict, checks
        if not runs and time.time() - started > 300:
            return "none", []
        time.sleep(20)
    return "timeout", []


def head_matches(cwd: str, repo: str, pr: int, sha: str) -> bool:
    try:
        return pr_state(cwd, repo, pr).get("headRefOid") == sha
    except GitError:
        return False


def failed_logs(cwd: str, repo: str, branch: str, sha: str, limit_lines: int = 250) -> str:
    runs = json.loads(gh(cwd, "run", "list", "--repo", repo, "--branch", branch, "--limit", "10",
                         "--json", "databaseId,headSha,conclusion,name") or "[]")
    out = []
    for r in runs:
        if r.get("headSha") == sha and r.get("conclusion") in ("failure", "cancelled", "timed_out"):
            text = gh(cwd, "run", "view", str(r["databaseId"]), "--repo", repo, "--log-failed", check=False)
            lines = text.splitlines()[-limit_lines:]
            out.append(f"## Workflow {r.get('name')} (run {r['databaseId']})\n" + "\n".join(lines))
    return "\n\n".join(out) or "No failed-step logs found; check the PR's checks page."


def post_review(cwd: str, repo: str, pr: int, sha: str, round_no: int, max_rounds: int, review: dict,
                extra: str = "", force_changes: bool = False) -> None:
    """Post the reviewer's result as a PR review (event COMMENT: the same account can't approve its own PR)."""
    approved = review["verdict"] == "approve" and not force_changes
    verdict = "Approved" if approved else "Changes requested"
    body = (f"**AFCC reviewer · round {round_no}/{max_rounds} · {verdict}**\n\n{review['summary']}{extra}")
    inline = [{"path": c["path"], "line": max(1, int(c["line"])), "side": "RIGHT",
               "body": f"**{c['severity']}** · {c['body']}"} for c in review.get("comments") or []]
    payload = {"body": body, "event": "COMMENT", "commit_id": sha, "comments": inline}
    refuse_forbidden(["gh", "api", "-X", "POST", f"repos/{repo}/pulls/{pr}/reviews"])
    ok = subprocess.run(["gh", "api", "-X", "POST", f"repos/{repo}/pulls/{pr}/reviews", "--input", "-"],
                        cwd=cwd, input=json.dumps(payload), capture_output=True, text=True).returncode == 0
    if not ok:  # a line outside the diff makes GitHub reject inline comments; fall back to one body
        listed = "\n".join(f"- `{c['path']}:{c['line']}` **{c['severity']}** · {c['body']}"
                           for c in review.get("comments") or [])
        payload = {"body": body + (f"\n\n{listed}" if listed else ""), "event": "COMMENT", "commit_id": sha}
        subprocess.run(["gh", "api", "-X", "POST", f"repos/{repo}/pulls/{pr}/reviews", "--input", "-"],
                       cwd=cwd, input=json.dumps(payload), capture_output=True, text=True, check=True)


def comment(cwd: str, repo: str, pr: int, body: str) -> None:
    gh(cwd, "pr", "comment", str(pr), "--repo", repo, "--body-file", "-", input=body, check=False)


def add_label(cwd: str, repo: str, pr: int, label: str) -> None:
    gh(cwd, "pr", "edit", str(pr), "--repo", repo, "--add-label", label, check=False)


REVIEW_CONTEXT = "afcc/review"


def set_review_status(cwd: str, repo: str, sha: str, state: str, description: str) -> None:
    """The reviewer's verdict as a commit status. The Auto-merge workflow merges on success + green CI."""
    gh(cwd, "api", "-X", "POST", f"repos/{repo}/statuses/{sha}", "-f", f"state={state}",
       "-f", f"context={REVIEW_CONTEXT}", "-f", f"description={description[:140]}")


def wait_merged(cwd: str, repo: str, pr: int, timeout_min: float) -> tuple[str, str | None]:
    """Wait for GitHub to merge the PR. Returns ("merged", merge sha) | ("closed", None) | ("open", None)."""
    deadline = time.time() + timeout_min * 60
    while True:
        st = pr_state(cwd, repo, pr)
        if st.get("state") == "MERGED" and st.get("mergeCommit"):
            return "merged", st["mergeCommit"]["oid"]
        if st.get("state") == "CLOSED":
            return "closed", None
        if time.time() > deadline:
            return "open", None
        time.sleep(15)


def delete_remote_branch(cwd: str, branch: str) -> None:
    git(cwd, "push", "--quiet", "origin", "--delete", branch, check=False)
