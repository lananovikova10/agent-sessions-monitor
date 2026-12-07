"""Release = bring the live checkout (the folder launchd and SwiftBar run from) up to origin/main,
reinstall what changed, smoke-test it and tag a GitHub release. Rollback = revert the merge on main."""
from __future__ import annotations

import os
import subprocess
import time

import gitops
from gitops import GitError, gh, git

REINSTALL = {"install.sh": ["./install.sh"], "install-menubar.sh": ["./install-menubar.sh"],
             "menubar/afcc.1m.sh": ["./install-menubar.sh"]}


def live_ready(root: str) -> tuple[bool, str]:
    """The live checkout must be on main with no local edits or unpushed commits."""
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if branch != "main":
        return False, f"the live checkout is on branch {branch}, not main"
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        return False, "the live checkout has uncommitted changes"
    git(root, "fetch", "--quiet", "origin")
    if int(git(root, "rev-list", "--count", "origin/main..HEAD") or 0):
        return False, "the live checkout has commits that aren't on origin/main"
    return True, ""


def _err_size(root: str) -> int:
    try:
        return os.path.getsize(os.path.join(root, "logs", "monitor.err.log"))
    except OSError:
        return 0


def _err_since(root: str, offset: int) -> str:
    try:
        with open(os.path.join(root, "logs", "monitor.err.log"), errors="replace") as fh:
            fh.seek(offset)
            return fh.read()[-6000:]
    except OSError:
        return ""


def smoke(root: str) -> dict:
    """Run the monitor once without AI and render the menu bar; report exit codes and new errors."""
    offset = _err_size(root)
    res = {}
    for name, cmd in (("sweep", ["/bin/zsh", "./run.sh", "--no-ai"]),
                      ("menubar", ["/bin/zsh", "-c", 'exec "$(command -v python3)" -I monitor/menubar.py'])):
        try:
            p = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=300)
            res[name] = {"exit": p.returncode, "stdout_tail": p.stdout[-1500:], "stderr_tail": p.stderr[-3000:]}
        except subprocess.TimeoutExpired:
            res[name] = {"exit": "timeout", "stdout_tail": "", "stderr_tail": ""}
    first = (res["menubar"]["stdout_tail"].lstrip().splitlines() or [""])[0]
    res["menubar"]["error_icon"] = first.startswith("✈ !") or "Monitor error" in res["menubar"]["stdout_tail"]
    res["new_err_log"] = _err_since(root, offset)
    res["ok"] = (res["sweep"]["exit"] == 0 and res["menubar"]["exit"] == 0 and not res["menubar"]["error_icon"]
                 and "Traceback" not in res["new_err_log"])
    return res


def deploy(root: str, log=None) -> dict:
    """Fast-forward the live checkout to origin/main, reinstall changed launch scripts, smoke-test."""
    prev = git(root, "rev-parse", "HEAD")
    git(root, "fetch", "--quiet", "origin")
    git(root, "merge", "--ff-only", "--quiet", "origin/main")
    new = git(root, "rev-parse", "HEAD")
    changed = [f for f in git(root, "diff", "--name-only", prev, new).splitlines() if f]
    reinstalled = []
    for f, cmd in REINSTALL.items():
        if f in changed and cmd not in reinstalled:
            subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=300)
            reinstalled.append(cmd)
    if log:
        log.info("deployed %s -> %s (%d files changed; reinstalled: %s)", prev[:8], new[:8], len(changed),
                 ", ".join(c[0] for c in reinstalled) or "nothing")
    return {"prev": prev, "new": new, "changed": changed, "reinstalled": [c[0] for c in reinstalled],
            "smoke": smoke(root)}


def tag_release(root: str, repo: str, sha: str, title: str, notes: str) -> str:
    tag = time.strftime("release-%Y%m%d-%H%M%S")
    git(root, "tag", "-a", tag, sha, "-m", title)
    git(root, "push", "--quiet", "origin", tag)
    gh(root, "release", "create", tag, "--repo", repo, "--title", title, "--notes-file", "-", input=notes)
    return tag


def rollback(root: str, repo: str, merge_sha: str, tag: str, ci_wait_min: float, log=None) -> dict:
    """Revert one squash-merge commit through a pull request (main only changes through PRs), wait for CI,
    merge it, redeploy and smoke-test."""
    ok, why = live_ready(root)
    if not ok:
        raise GitError(f"can't roll back: {why}")
    branch = f"afcc/revert-{tag}"
    wt = os.path.join(root, ".worktrees", f"revert-{tag}")
    gitops.ensure_worktree(root, wt, branch)
    try:
        proc = subprocess.run(["git", "revert", "--no-edit", merge_sha], cwd=wt, capture_output=True, text=True)
        if proc.returncode != 0:
            subprocess.run(["git", "revert", "--abort"], cwd=wt, capture_output=True)
            raise GitError(f"revert of {merge_sha[:8]} has conflicts; roll back by hand")
        gitops.push(wt, branch)
        pr = gitops.create_pr(wt, repo, branch, f"Roll back {tag}",
                              f"Reverts {merge_sha[:8]}, released as {tag}, because the post-release check found "
                              "it broke the product.\n\n_Opened by the AFCC improvement loop._")
        sha = gitops.head(wt)
        gitops.set_review_status(root, repo, sha, "success", f"Rollback of {tag}: revert, no review needed")
        state, revert_sha = gitops.wait_merged(root, repo, pr, ci_wait_min + 10)
        if state != "merged":
            raise GitError(f"rollback PR #{pr} wasn't merged by GitHub ({state}); check CI and the Auto-merge run")
    finally:
        gitops.remove_worktree(root, wt, branch)
    gitops.delete_remote_branch(root, branch)
    if log:
        log.info("rolled back %s through PR #%s", merge_sha[:8], pr)
    git(root, "fetch", "--quiet", "origin")
    git(root, "merge", "--ff-only", "--quiet", "origin/main")
    return {"revert": revert_sha, "pr": pr, "smoke": smoke(root)}
