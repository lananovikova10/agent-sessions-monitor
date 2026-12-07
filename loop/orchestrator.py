"""Improvement loop coordinator. One run: review tickets and logs, start up to N ticket pipelines, drive each
pipeline through develop -> CI -> review (max rounds) -> merge -> release -> post-release check.

Started by launchd every 8 hours (install-loop.sh), or by hand: ./run-loop.sh [--dry-run] [--only LAN-5]

Pipeline stages, saved in state/loop-state.json so an interrupted run resumes:
  develop -> ci -> review -> merge (GitHub merges) -> release -> released | rolled_back
  any stage -> parked (needs a human; labelled needs-human in Linear and on the PR)
"""
from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import agents  # noqa: E402
import bughunt  # noqa: E402
import fixtures  # noqa: E402
import gitops  # noqa: E402
import guard  # noqa: E402
import release  # noqa: E402
from agents import AgentError  # noqa: E402
from gitops import GitError  # noqa: E402

ROOT = os.path.dirname(HERE)
STATE_DIR = os.path.join(ROOT, "state")
STATE_PATH = os.path.join(STATE_DIR, "loop-state.json")
WT_DIR = os.path.join(ROOT, ".worktrees")
ACTIVE = ("develop", "ci", "review", "merge", "release")

log = logging.getLogger("loop")


# --------------------------------------------------------------------------- pure helpers (unit-tested)

def order_candidates(cands: list[dict], cfg: dict, exclude: set[str]) -> list[dict]:
    """Eligible tickets, To do first, then by priority (Urgent=1 ... Low=4, None=0 last), then oldest."""
    st, skip = cfg["status"], set(cfg["loop"]["skip_labels"])
    open_ids = {c["id"] for c in cands if c.get("status") not in (st.get("done"), st.get("canceled"))}
    ok = [c for c in cands if c.get("status") in (st["todo"], st["backlog"])
          and not skip & set(c.get("labels") or []) and c["id"] not in exclude
          and not open_ids & set(c.get("blocked_by") or [])]
    return sorted(ok, key=lambda c: (0 if c["status"] == st["todo"] else 1,
                                     c.get("priority") or 5, c.get("created_at") or "", c["id"]))


def slug(ticket_id: str) -> str:
    return ticket_id.lower().replace(" ", "-")


def review_feedback(review: dict) -> str:
    lines = [f"- [{c['severity']}] {c['path']}:{c['line']}: {c['body']}" for c in review.get("comments") or []]
    return f"Reviewer summary: {review.get('summary', '')}\n" + ("\n".join(lines) or "(no line comments)")


def blocking(review: dict) -> bool:
    return review.get("verdict") != "approve" or any(c.get("severity") == "must" for c in review.get("comments") or [])


def hunt_feedback(h: dict | None) -> str:
    """Bug hunter results as text for the reviewer and the developer."""
    if not h:
        return "The bug hunter did not run on this build (no dashboard or menu bar code changed, or it failed)."
    sc = h.get("scenarios") or []
    lines = [f"Bug hunter: {sum(1 for s in sc if s['result'] == 'pass')}/{len(sc)} scenarios passed. "
             f"{h.get('summary', '')}"]
    lines += [f"- scenario failed: {s['name']}: {s.get('note', '')}" for s in sc if s["result"] == "fail"]
    for r in h.get("regressions") or []:
        shot = f" Screenshot: {r['screenshot_local']}" if r.get("screenshot_local") else ""
        lines.append(f"- [{r['severity']}] regression: {r['title']}. Steps: {r['steps']} Expected: {r['expected']} "
                     f"Actual: {r['actual']}.{shot}")
    return "\n".join(lines)


def hunt_public_line(h: dict | None) -> str:
    """Counts only: the bug hunter sees real session data, and the PR is public."""
    if not h:
        return ""
    sc = h.get("scenarios") or []
    return (f"\n\n**Bug hunter:** {sum(1 for s in sc if s['result'] == 'pass')}/{len(sc)} scenarios passed, "
            f"{len(h.get('regressions') or [])} regressions (details and screenshots are kept privately).")


CORE_SCENARIO = re.compile(r"^\s*(?:scenario\s*)?(1[01]?|[2-9])\b", re.I)


def skipped_core(h: dict | None) -> list[str]:
    """Core scenarios (1-9 and 11) the bug hunter skipped; 10 is the ticket's own and may be untestable."""
    out = []
    for s in (h or {}).get("scenarios") or []:
        m = CORE_SCENARIO.match(s.get("name") or "")
        if s.get("result") == "skip" and m and m.group(1) != "10":
            out.append(s["name"])
    return out


def blocking_regressions(h: dict | None) -> list[dict]:
    return [r for r in (h or {}).get("regressions") or [] if r.get("severity") in ("high", "medium")]


def tail(path: str, n: int) -> str:
    try:
        with open(path, errors="replace") as fh:
            return "".join(fh.readlines()[-n:])
    except OSError:
        return ""


# --------------------------------------------------------------------------- the loop

class Loop:
    def __init__(self, cfg: dict, dry_run: bool = False):
        self.cfg, self.dry = cfg, dry_run
        self.L, self.repo = cfg["loop"], cfg["loop"]["github_repo"]
        self.st = cfg["status"]
        self.lock = threading.RLock()
        self.release_lock = threading.Lock()
        self.deadline = time.time() + float(self.L["run_time_limit_hours"]) * 3600
        self.cost = 0.0
        try:
            with open(STATE_PATH) as fh:
                self.state = json.load(fh)
        except (OSError, json.JSONDecodeError):
            self.state = {"pipelines": {}, "releases": [], "runs": []}

    # ---- plumbing
    def save(self) -> None:
        with self.lock:
            tmp = STATE_PATH + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(self.state, fh, indent=2, ensure_ascii=False)
            os.replace(tmp, STATE_PATH)

    def agent(self, role: str, task: str, *, cwd: str, tools: list[str], schema: dict, mcp: bool = False,
              mcp_config: str | None = None, resume: str | None = None) -> tuple[dict, str]:
        key = {"postrelease": "coordinator", "uploader": "clerk"}.get(role, role)
        kw = dict(cwd=cwd, model=self.cfg["models"][key], budget=self.cfg["budget_usd"][key],
                  timeout_min=self.cfg["timeouts_min"][key], tools=tools, schema=schema, mcp=mcp,
                  mcp_config=mcp_config, log=log)
        for attempt in range(3):
            try:
                out, sid, cost = agents.run(role, task, resume=resume, **kw)
                break
            except AgentError as exc:
                if gitops.is_transient(str(exc)) and attempt < 2:
                    log.warning("%s agent hit a temporary error, retrying in %d s: %s", role, 60 * 3 ** attempt,
                                str(exc)[:200])
                    time.sleep(60 * 3 ** attempt)
                    continue
                if not resume or gitops.is_transient(str(exc)):
                    raise
                log.warning("resuming session %s failed; starting a fresh %s session", resume, role)
                resume = None
        with self.lock:
            self.cost += cost
        return out, sid

    def clerk(self, instruction: str) -> dict:
        """Linear writes go through one small agent with only Linear tools."""
        task = (f"Team: {self.L['linear_team']}. Project: {self.L['linear_project']}.\n\n{instruction}")
        out, _ = self.agent("clerk", task, cwd=ROOT, tools=agents.LINEAR_READ + agents.LINEAR_WRITE,
                            schema=agents.CLERK_SCHEMA, mcp=True)
        if not out.get("ok"):
            log.warning("Linear update not fully done: %s", out.get("error"))
        return out

    def note(self, p: dict, text: str) -> None:
        p.setdefault("history", []).append(f"{time.strftime('%Y-%m-%d %H:%M')} {text}")
        log.info("%s: %s", p["id"], text)
        self.save()

    def out_of_time(self) -> bool:
        return time.time() > self.deadline

    # ---- coordinator
    def coordinate(self, only: str | None) -> list[dict]:
        pipes = self.state["pipelines"]
        active = [p for p in pipes.values() if p["stage"] in ACTIVE]
        parked = {k for k, p in pipes.items() if p["stage"] == "parked"}
        logs = {
            "monitor.log (last 40 lines)": tail(os.path.join(ROOT, "logs", "monitor.log"), 40),
            "monitor.err.log (last 80 lines)": tail(os.path.join(ROOT, "logs", "monitor.err.log"), 80),
            "loop.log warnings and errors (last 40)": "".join(
                ln for ln in tail(os.path.join(ROOT, "logs", "loop.log"), 400).splitlines(True)
                if " WARNING " in ln or " ERROR " in ln)[-6000:],
        }
        try:
            with open(os.path.join(STATE_DIR, "latest.json")) as fh:
                latest = json.load(fh)
            logs["last monitor sweep"] = json.dumps({"checked_at": time.strftime(
                "%Y-%m-%d %H:%M", time.localtime(latest.get("checked_at") or 0)), "advice_error": latest.get("error"),
                "notices": latest.get("notices"), "sessions": len(latest.get("sessions", []))})
        except (OSError, json.JSONDecodeError):
            logs["last monitor sweep"] = "state/latest.json missing"
        task = json.dumps({
            "dry_run": self.dry,
            "team": self.L["linear_team"], "project": self.L["linear_project"],
            "statuses": self.st, "skip_labels": self.L["skip_labels"],
            "free_slots": max(0, int(self.L["max_developers"]) - len(active)),
            "in_flight": [{"id": p["id"], "stage": p["stage"], "pr": p.get("pr")} for p in active],
            "parked": sorted(parked),
            "recent_releases": self.state["releases"][-5:],
            "logs": logs,
        }, ensure_ascii=False, indent=1)
        out, _ = self.agent("coordinator", task, cwd=ROOT, schema=agents.COORDINATOR_SCHEMA, mcp=True,
                            tools=agents.LINEAR_READ + ([] if self.dry else agents.LINEAR_WRITE))
        log.info("coordinator: %d candidates, skip %s, created %s. %s", len(out["candidates"]),
                 [s["id"] for s in out["skip"]], [c["id"] for c in out["created"]], out["notes"])

        if out.get("rollback_release") and not self.dry:
            self.rollback_by_tag(out["rollback_release"], "the coordinator found errors in the logs after it")

        by_id = {c["id"]: c for c in out["candidates"]}
        for p in active:  # tickets canceled or finished by hand stop their pipeline
            c = by_id.get(p["id"])
            if c and c["status"] in (self.st["canceled"], self.st["done"]):
                p["stage"] = "abandoned"
                self.note(p, f"ticket moved to {c['status']} in Linear; pipeline stopped")
                if p.get("pr"):
                    gitops.comment(ROOT, self.repo, p["pr"], "Ticket closed in Linear; the loop stopped work here.")
        active = [p for p in active if p["stage"] in ACTIVE]

        skipped = {s["id"] for s in out["skip"]}
        exclude = skipped | {p["id"] for p in active}
        ordered = order_candidates(out["candidates"], self.cfg, exclude)
        if only:  # one ticket: resume its pipeline if it's in flight, else start it regardless of its status
            mine = [p for p in active if p["id"] == only]
            if mine:
                log.info("--only %s: resuming its pipeline at stage %s", only, mine[0]["stage"])
                return mine
            active = []
            ordered = [c for c in ordered if c["id"] == only] or [{"id": only, "title": only, "status": "manual"}]
        picks = ordered[:max(0, int(self.L["max_developers"]) - len(active))]
        log.info("picked %s", [c["id"] for c in picks] or "nothing")
        if self.dry or not picks:
            self.state["last_plan"] = {"at": time.time(), "picks": [c["id"] for c in picks],
                                       "skip": out["skip"], "notes": out["notes"]}
            self.save()
            return active if not self.dry else []

        ids = ", ".join(c["id"] for c in picks)
        got = self.clerk(
            f"For each of these issues: {ids}\n"
            f"1. Set the status to \"{self.st['in_progress']}\".\n"
            f"2. If it has the label needs-human, remove that label.\n"
            f"3. Add the comment: \"Picked up by the improvement loop. Branch: {self.L['branch_prefix']}<issue id in "
            f"lower case>.\"\n"
            "Then return every issue in `tickets` with its full description (verbatim markdown) and URL.")
        tickets = {t["id"]: t for t in got.get("tickets", [])}
        for c in picks:
            t = tickets.get(c["id"], {})
            old = self.state["pipelines"].get(c["id"], {})
            p = {**old, "id": c["id"], "title": t.get("title") or c.get("title"), "url": t.get("url"),
                 "description": t.get("description") or "", "branch": self.L["branch_prefix"] + slug(c["id"]),
                 "worktree": os.path.join(WT_DIR, slug(c["id"])), "ci_rounds": 0, "review_rounds": 0,
                 "approved": False, "started_at": time.time()}
            p["stage"] = "ci" if old.get("pr") else "develop"
            self.state["pipelines"][c["id"]] = p
            self.note(p, "restarted after being parked" if old else "picked up")
            active.append(p)
        return active

    # ---- pipeline
    def run_pipeline(self, p: dict) -> None:
        threading.current_thread().name = p["id"]
        steps = {"develop": self.develop, "ci": self.ci, "review": self.review, "merge": self.merge,
                 "release": self.release_stage}
        try:
            while p["stage"] in steps and not self.out_of_time():
                if p.get("pr") and gitops.pr_state(ROOT, self.repo, p["pr"]).get("state") == "CLOSED":
                    p["stage"] = "abandoned"
                    self.note(p, "PR was closed by hand; pipeline stopped")
                    break
                if steps[p["stage"]](p) == "wait":
                    break
                self.save()
        except Exception as exc:  # one pipeline failing must not stop the others
            if gitops.is_transient(str(exc)):
                log.warning("temporary error at stage %s, resumes next run: %s", p["stage"], str(exc)[:300])
                self.note(p, f"temporary error at stage {p['stage']}; resumes next run")
            else:
                log.exception("pipeline error")
                self.park(p, f"loop error: {exc}")
        if self.out_of_time() and p["stage"] in ACTIVE:
            self.note(p, f"run time limit reached at stage {p['stage']}; continues next run")

    def dev_turn(self, p: dict, task: str) -> dict | None:
        out, sid = self.agent("developer", task, cwd=p["worktree"], tools=agents.DEV_TOOLS,
                              schema=agents.DEVELOPER_SCHEMA, resume=p.get("dev_session"))
        p["dev_session"] = sid
        p["dev_summary"] = out
        self.save()
        return self.check_dev_work(p, out)

    def check_dev_work(self, p: dict, out: dict) -> dict | None:
        """After a developer turn: blocked? committed? guard clean? Returns the summary when ready to push."""
        if out["status"] == "blocked":
            self.park(p, f"developer is blocked: {out.get('blocked_reason') or out['summary']}")
            return None
        if gitops.commit_leftovers(p["worktree"]):
            self.note(p, "committed changes the developer left uncommitted")
        if gitops.commits_ahead(p["worktree"]) == 0:
            self.park(p, "developer finished without any commits")
            return None
        for _ in range(2):  # guard problems get two fix attempts
            problems = guard.check(p["worktree"], ROOT, gitops.changed_files(p["worktree"]),
                                   self.L["protected_paths"],
                                   rewrite_base=f"origin/{p['branch']}" if p.get("pr") else "origin/main")
            if not problems:
                return out
            self.note(p, f"push blocked by guard ({len(problems)} problems); developer fixes")
            out, _ = self.agent("developer", "Before this can be pushed, fix:\n- " + "\n- ".join(problems),
                                cwd=p["worktree"], tools=agents.DEV_TOOLS, schema=agents.DEVELOPER_SCHEMA,
                                resume=p["dev_session"])
            gitops.commit_leftovers(p["worktree"])
        self.park(p, "change still breaks the protected-path or privacy guard after two fixes")
        return None

    def develop(self, p: dict):
        gitops.ensure_worktree(ROOT, p["worktree"], p["branch"])
        if p.get("dev_summary", {}).get("status") == "done" and gitops.commits_ahead(p["worktree"]) > 0:
            self.note(p, "developer's committed work found; continuing to push and PR without a new turn")
            out = self.check_dev_work(p, p["dev_summary"])
        else:
            task = (f"Ticket {p['id']}: {p['title']}\n\n{p['description']}\n\n"
                    f"You are in a git worktree on branch {p['branch']}, based on origin/main. Implement the "
                    "ticket, add or update tests, run them, and commit.")
            out = self.dev_turn(p, task)
        if not out:
            return
        gitops.push(p["worktree"], p["branch"])
        body = self.pr_body(p, out)
        title = f"{p['id']}: {out['pr_title']}"
        if guard.find_private(title + body, guard.private_terms(ROOT)):
            title, body = f"{p['id']}: {p['title']}", f"Implements {p['id']}.\n\n_Opened by the AFCC improvement loop._"
        p["pr"] = gitops.create_pr(p["worktree"], self.repo, p["branch"], title, body)
        p["stage"] = "ci"
        self.note(p, f"opened PR #{p['pr']}")
        url = f"https://github.com/{self.repo}/pull/{p['pr']}"
        self.clerk(f"On issue {p['id']}: add the comment \"Pull request opened: {url}\".")

    def pr_body(self, p: dict, out: dict) -> str:
        changes = "\n".join(f"- {c}" for c in out.get("changes") or [])
        tests = "\n".join(f"- {t}" for t in out.get("tests") or [])
        return (f"Implements {p['id']}: {p['title']}\n\n## Summary\n{out['summary']}\n\n## Changes\n{changes}\n\n"
                f"## Tests\n{tests}\n\n_Opened by the AFCC improvement loop. CI and an agent review gate the merge._")

    def ci(self, p: dict):
        sha = gitops.head(p["worktree"])
        result, checks = gitops.wait_checks(ROOT, self.repo, p["pr"], sha, self.cfg["timeouts_min"]["ci_wait"])
        if result == "pass":
            p["stage"] = "merge" if p.get("approved") else "review"
            self.note(p, f"CI green on {sha[:8]}")
            return
        if result in ("none", "timeout"):  # usually a GitHub Actions outage or backlog: wait, don't park
            p["ci_missing"] = p.get("ci_missing", 0) + 1
            what = "no CI checks were reported" if result == "none" else "CI did not finish in time"
            if p["ci_missing"] >= 3:
                return self.park(p, f"{what}, {p['ci_missing']} runs in a row; check GitHub Actions")
            self.note(p, f"{what} (GitHub Actions may be down); retrying next run")
            return "wait"
        p["ci_missing"] = 0
        if p["ci_rounds"] >= int(self.L["max_ci_rounds"]):
            return self.park(p, f"CI still failing after {p['ci_rounds']} fix attempts")
        p["ci_rounds"] += 1
        failed = [c["name"] for c in checks if c.get("bucket") in ("fail", "cancel")]
        self.note(p, f"CI failed ({', '.join(failed)}); fix attempt {p['ci_rounds']}/{self.L['max_ci_rounds']}")
        logs = gitops.failed_logs(ROOT, self.repo, p["branch"], sha)
        out = self.dev_turn(p, f"CI failed on your branch. Failing checks: {', '.join(failed)}.\n\n"
                               f"Logs of the failed steps:\n```\n{logs}\n```\nFix the cause, run the tests, commit.")
        if out:
            p["approved"] = False  # code changed: needs review again
            gitops.push(p["worktree"], p["branch"])

    def review(self, p: dict):
        if not p.get("review_status_set"):
            self.clerk(f"Set the status of issue {p['id']} to \"{self.st['review']}\".")
            p["review_status_set"] = True
        rnd, mx = p["review_rounds"] + 1, int(self.L["max_review_rounds"])
        sha = gitops.head(p["worktree"])
        files = gitops.changed_files(p["worktree"])
        hunt = p.get("last_hunt") if p.get("hunt_sha") == sha else None
        if hunt is None and bughunt.touches_ui(files):
            hunt = self.hunt("pr", p, files)
            p["hunt_sha"], p["last_hunt"] = sha, hunt
        prev = f"\n\nYour previous review (round {rnd - 1}):\n{review_feedback(p['last_review'])}" \
            if p.get("last_review") else ""
        task = (f"Review round {rnd} of {mx} for PR #{p['pr']}, ticket {p['id']}: {p['title']}\n\n"
                f"Ticket:\n{p['description']}\n\nDeveloper's summary:\n{json.dumps(p.get('dev_summary'), indent=1)}"
                f"{prev}\n\nBug hunter results on this build (it ran the dashboard in a browser):\n"
                f"{hunt_feedback(hunt)}\n\nDiff against origin/main:\n```diff\n{gitops.diff_vs_main(p['worktree'])}\n```")
        out, _ = self.agent("reviewer", task, cwd=p["worktree"], tools=agents.REVIEW_TOOLS,
                            schema=agents.REVIEWER_SCHEMA)
        regressions = blocking_regressions(hunt)
        gitops.post_review(ROOT, self.repo, p["pr"], sha, rnd, mx, out, extra=hunt_public_line(hunt),
                           force_changes=bool(regressions))
        p["review_rounds"], p["last_review"] = rnd, out
        if not blocking(out) and not regressions:
            p["approved"], p["approved_sha"], p["stage"] = True, sha, "merge"
            return self.note(p, f"review round {rnd}: approved")
        gitops.set_review_status(ROOT, self.repo, sha, "failure", f"Changes requested in review round {rnd}/{mx}")
        if rnd >= mx:
            return self.park(p, f"not approved after {rnd} review rounds")
        self.note(p, f"review round {rnd}: changes requested ({len(out['comments'])} comments, "
                     f"{len(regressions)} bug-hunter regressions)")
        hunt_part = ("\n\nThe bug hunter found regressions in this build. Fix every high and medium one:\n"
                     + hunt_feedback(hunt)) if regressions else ""
        fixed = self.dev_turn(p, "The reviewer asked for changes. Fix every `must` and `should` item; fix a `nit` "
                                 "when it's cheap. Run the tests and commit.\n\n" + review_feedback(out) + hunt_part)
        if fixed:
            gitops.push(p["worktree"], p["branch"])
            p["stage"] = "ci"

    def merge(self, p: dict):
        """Keep the approved branch up to date with main, post the approval, and wait for GitHub to merge."""
        if not gitops.up_to_date_with_main(p["worktree"]):
            if not gitops.merge_main(p["worktree"]):
                p["approved"], p["stage"] = False, "ci"
                out = self.dev_turn(p, "origin/main moved and now conflicts with your branch. Run "
                                       "`git merge origin/main`, resolve the conflicts, run the tests, commit.")
                if out:
                    gitops.push(p["worktree"], p["branch"])
                return
            gitops.push(p["worktree"], p["branch"])
            self.note(p, "merged origin/main into the branch; waiting for CI again")
            sha = gitops.head(p["worktree"])
            result, _ = gitops.wait_checks(ROOT, self.repo, p["pr"], sha, self.cfg["timeouts_min"]["ci_wait"])
            if result != "pass":
                p["approved"], p["stage"] = False, "ci"
                return
        sha = gitops.head(p["worktree"])
        rnd = p["review_rounds"]
        gitops.set_review_status(ROOT, self.repo, sha, "success", f"Approved in review round {rnd}/"
                                 f"{self.L['max_review_rounds']}" + ("" if sha == p.get("approved_sha") else
                                                                     ", then main merged in"))
        self.note(p, f"approval posted on {sha[:8]}; waiting for GitHub to merge PR #{p['pr']}")
        state, merge_sha = gitops.wait_merged(ROOT, self.repo, p["pr"], self.cfg["timeouts_min"]["merge_wait"])
        if state == "merged":
            p["merge_sha"], p["stage"] = merge_sha, "release"
            return self.note(p, f"GitHub merged PR #{p['pr']} as {merge_sha[:8]}")
        if state == "closed":
            p["stage"] = "abandoned"
            return self.note(p, "PR was closed without merging; pipeline stopped")
        if not gitops.up_to_date_with_main(p["worktree"]):
            return self.note(p, "main moved before GitHub merged; updating the branch again")
        p["merge_waits"] = p.get("merge_waits", 0) + 1
        if p["merge_waits"] >= 3:
            return self.park(p, "approved and green, but GitHub's Auto-merge workflow didn't merge it; check its runs")
        self.note(p, "approved and green, but not merged yet; checking again next run")
        return "wait"

    def release_stage(self, p: dict):
        """GitHub merged the PR: deploy it from the live checkout, tag, check, and clean up."""
        ok, why = release.live_ready(ROOT)
        if not ok:
            if p.get("waiting_reason") != why:
                p["waiting_reason"] = why
                self.note(p, f"merged, but not released yet: {why}. Retrying next run.")
            return "wait"
        with self.release_lock:
            self.release(p, p["merge_sha"])
        gitops.remove_worktree(ROOT, p["worktree"], p["branch"])
        gitops.delete_remote_branch(ROOT, p["branch"])

    def release(self, p: dict, merge_sha: str) -> None:
        dep = release.deploy(ROOT, log)
        title = f"{p['id']}: {p['title']}"
        tag = release.tag_release(ROOT, self.repo, dep["new"], title,
                                  f"{title}\n\nPR #{p['pr']} · merged {merge_sha[:8]}\n\n_Released by the AFCC "
                                  "improvement loop._")
        rec = {"tag": tag, "ticket": p["id"], "pr": p["pr"], "merge_sha": merge_sha, "at": time.time(),
               "status": "released", "smoke_ok": dep["smoke"]["ok"]}
        self.state["releases"].append(rec)
        self.note(p, f"released {tag}; smoke test {'passed' if dep['smoke']['ok'] else 'FAILED'}")
        hunt = self.hunt("release", p, dep["changed"])
        rec["bug_hunt"] = {k: (hunt or {}).get(k) for k in ("summary", "scenarios", "regressions", "reported")}
        task = json.dumps({"release": rec, "ticket": {"id": p["id"], "title": p["title"]},
                           "changed_files": dep["changed"], "reinstalled": dep["reinstalled"],
                           "smoke": dep["smoke"], "bug_hunt": rec["bug_hunt"] if hunt else "did not run",
                           "team": self.L["linear_team"], "project": self.L["linear_project"]},
                          ensure_ascii=False, indent=1)
        out, _ = self.agent("postrelease", task, cwd=ROOT, schema=agents.POSTRELEASE_SCHEMA, mcp=True,
                            tools=agents.LINEAR_READ + agents.LINEAR_WRITE)
        rec["check"] = out
        self.note(p, f"post-release check: {out['action']} ({out['reason']})")
        if out["action"] == "rollback":
            self.rollback(rec, out["reason"], [c["id"] for c in out["created"]])
            p["stage"] = "rolled_back"
        else:
            p["stage"] = "released"
            extra = f" Follow-up tickets: {', '.join(c['id'] for c in out['created'])}." if out["created"] else ""
            self.clerk(f"Set the status of issue {p['id']} to \"{self.st['done']}\" and add the comment "
                       f"\"Merged in PR #{p['pr']} and released as {tag}.{extra}\"")
        self.save()

    # ---- bug hunter
    def hunt(self, mode: str, p: dict, files: list[str]) -> dict | None:
        """Run the bug hunter on the branch build ("pr") or the live build ("release"). Never raises."""
        bh = self.cfg.get("bughunter", {})
        if not bh.get("enabled", True):
            return None
        out_dir = bughunt.new_run_dir(STATE_DIR, f"{slug(p['id'])}-{mode}")
        try:
            builds, py = {}, bughunt._python()
            if mode == "pr":
                builds["branch"] = bughunt.build(p["worktree"], ROOT, out_dir, "branch")
                builds["branch-fixtures"] = fixtures.build(p["worktree"], out_dir, "branch-fixtures", py)
            builds["live"] = bughunt.build(ROOT, ROOT, out_dir, "live")
            builds["live-fixtures"] = fixtures.build(ROOT, out_dir, "live-fixtures", py)
            with bughunt.Server(os.path.join(out_dir, "site")) as srv:
                cfgp = bughunt.mcp_config(out_dir, srv.port, bh.get("playwright_mcp", "@playwright/mcp@0.0.86"))
                task = json.dumps({
                    "mode": mode,
                    "ticket": {"id": p["id"], "title": p["title"], "description": p.get("description", "")},
                    "changed_files": files,
                    "urls": {k: f"http://127.0.0.1:{srv.port}/{k}/index.html" for k in builds},
                    "menubar_output_files": {k: v["menubar"]["file"] for k, v in builds.items()},
                    "build_results": builds, "screenshot_dir": os.path.join(out_dir, "shots"),
                    "team": self.L["linear_team"], "project": self.L["linear_project"],
                    "bug_label": bh.get("label", "bug-hunter"),
                }, ensure_ascii=False, indent=1)
                kw = dict(cwd=ROOT, schema=agents.BUGHUNT_SCHEMA, mcp=True, mcp_config=cfgp,
                          tools=bughunt.BROWSER_TOOLS + agents.LINEAR_READ + agents.LINEAR_WRITE + ["Read"])
                res, sid = self.agent("bughunter", task, **kw)
                skipped = skipped_core(res)
                if skipped:  # core scenarios are required; ask once more, in the same session
                    log.info("%s: bug hunter skipped core scenarios %s; asking it to run them", p["id"], skipped)
                    res, _ = self.agent("bughunter", "You skipped required core scenarios: " + "; ".join(skipped)
                                        + ". Open the fixture build again, run exactly those now, and return the "
                                        "complete result with every scenario, including the ones you already ran.",
                                        resume=sid, **kw)
        except Exception as exc:  # the bug hunter is advisory; a failure must not stop the pipeline
            log.warning("%s: bug hunter (%s) failed: %s", p["id"], mode, exc)
            return None
        res["dir"] = out_dir
        with open(os.path.join(out_dir, "results.json"), "w") as fh:
            json.dump(res, fh, indent=1, ensure_ascii=False)
        for r in res.get("regressions") or []:  # give the developer a copy it can open from its worktree
            f = bughunt.resolve_shot(out_dir, r.get("screenshot"))
            if f and mode == "pr":
                dst = os.path.join(p["worktree"], "state", "bughunt", os.path.basename(f))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy(f, dst)
                r["screenshot_local"] = os.path.relpath(dst, p["worktree"])
        self.note(p, f"bug hunter ({mode}): {sum(1 for s in res['scenarios'] if s['result'] == 'pass')}/"
                     f"{len(res['scenarios'])} scenarios passed, {len(res['regressions'])} regressions, "
                     f"reported {[r['id'] for r in res['reported']]}")
        self.attach_shots(res)
        return res

    def attach_shots(self, hunt: dict) -> None:
        """Upload the screenshots of bugs the hunter reported and post them on their Linear issues."""
        items = [(r["id"], bughunt.resolve_shot(hunt["dir"], r.get("screenshot"))) for r in hunt.get("reported") or []]
        items = [(i, f) for i, f in items if f]
        if not items:
            return
        shots = os.path.join(hunt["dir"], "shots")
        listing = "\n".join(f"- issue {i}: path {f}, size {os.path.getsize(f)} bytes, content type "
                            f"{'image/png' if f.endswith('.png') else 'image/jpeg'}" for i, f in items)
        task = (f"Attach these screenshots to their Linear issues, one file at a time:\n{listing}\n\n"
                "For each file: 1) call prepare_file_upload with its filename, content type and exact size; "
                "2) right away run `curl -sS -X PUT --data-binary @<path> -H '<header>: <value>' ... '<url>'` "
                "with every header from uploadRequest.headers, verbatim; 3) call save_comment on the issue with "
                "the body \"Screenshot from the bug hunter:\" followed by the returned markdown.")
        try:
            self.agent("uploader", task, cwd=ROOT, schema=agents.CLERK_SCHEMA, mcp=True,
                       tools=agents.LINEAR_UPLOAD + ["mcp__linear-server__save_comment",
                                                     f"Bash(curl -sS -X PUT --data-binary @{shots}/*)"])
        except AgentError as exc:
            log.warning("screenshot upload failed: %s", exc)

    def rollback(self, rec: dict, reason: str, new_tickets: list[str]) -> None:
        res = release.rollback(ROOT, self.repo, rec["merge_sha"], rec["tag"], self.cfg["timeouts_min"]["ci_wait"], log)
        rec["status"], rec["rolled_back_at"], rec["revert_sha"] = "rolled_back", time.time(), res["revert"]
        rec["revert_pr"] = res["pr"]
        release.tag_release(ROOT, self.repo, res["revert"], f"Roll back {rec['tag']} ({rec['ticket']})",
                            f"Reverts {rec['merge_sha'][:8]} from PR #{rec['pr']}.\n\nReason: {reason}")
        fixes = f" Fix tickets: {', '.join(new_tickets)}." if new_tickets else ""
        self.clerk(f"Set the status of issue {rec['ticket']} to \"{self.st['backlog']}\" and add the comment "
                   f"\"Release {rec['tag']} was rolled back: {reason}.{fixes}\"")
        log.warning("rolled back %s: %s (smoke after rollback %s)", rec["tag"], reason,
                    "passed" if res["smoke"]["ok"] else "FAILED")
        self.save()

    def rollback_by_tag(self, tag: str, reason: str) -> None:
        rec = next((r for r in self.state["releases"] if r["tag"] == tag and r["status"] == "released"), None)
        if not rec:
            log.warning("coordinator asked to roll back %s, but no such live release is recorded", tag)
            return
        with self.release_lock:
            self.rollback(rec, reason, [])

    def park(self, p: dict, reason: str) -> None:
        p["stage"], p["parked_reason"] = "parked", reason
        self.note(p, f"parked: {reason}")
        if p.get("pr"):
            try:
                gitops.set_review_status(ROOT, self.repo, gitops.head(p["worktree"]), "failure",
                                         "Stopped: needs a person")
            except GitError:
                pass
            gitops.ensure_label(ROOT, self.repo, "needs-human", "d93f0b", "The improvement loop needs a person here")
            gitops.add_label(ROOT, self.repo, p["pr"], "needs-human")
            gitops.comment(ROOT, self.repo, p["pr"], f"**AFCC loop stopped here:** {reason}")
        try:
            self.clerk(f"On issue {p['id']}: add the label \"needs-human\" (create it in team "
                       f"{self.L['linear_team']} if it doesn't exist) and add the comment \"The improvement loop "
                       f"stopped: {reason}. To retry, remove the needs-human label and move the issue to "
                       f"{self.st['todo']}.\"")
        except AgentError as exc:
            log.error("couldn't update Linear for parked %s: %s", p["id"], exc)
        self.save()


# --------------------------------------------------------------------------- entry point

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.path.join(HERE, "loop.toml"))
    ap.add_argument("--dry-run", action="store_true", help="run the coordinator and print its plan; change nothing")
    ap.add_argument("--only", help="work on this one ticket (still subject to the slot limit)")
    args = ap.parse_args()

    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(threadName)s] %(message)s",
                        handlers=[logging.FileHandler(os.path.join(ROOT, "logs", "loop.log")),
                                  logging.StreamHandler(sys.stdout)])
    lock = open(os.path.join(STATE_DIR, "loop.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("another loop run is in progress; exiting")
        return 0
    with open(args.config, "rb") as fh:
        cfg = tomllib.load(fh)
    loop = Loop(cfg, dry_run=args.dry_run)
    started = time.time()
    threading.current_thread().name = "coordinator"
    log.info("loop run starts%s", " (dry run)" if args.dry_run else "")
    try:
        active = loop.coordinate(args.only)
    except (AgentError, GitError) as exc:
        log.error("coordinator failed: %s", exc)
        return 1
    if active:
        with ThreadPoolExecutor(max_workers=int(cfg["loop"]["max_developers"])) as pool:
            list(pool.map(loop.run_pipeline, active))
    summary = {p["id"]: p["stage"] for p in loop.state["pipelines"].values()
               if p.get("started_at", 0) >= started or p["stage"] in ACTIVE}
    loop.state["runs"] = (loop.state.get("runs", []) + [{"at": started, "minutes": round((time.time() - started) / 60),
                                                         "cost_usd": round(loop.cost, 2), "pipelines": summary,
                                                         "dry_run": args.dry_run}])[-50:]
    if not args.dry_run:
        loop.save()
    log.info("loop run done in %.0f min, $%.2f; pipelines: %s", (time.time() - started) / 60, loop.cost,
             summary or "none")
    return 0


if __name__ == "__main__":
    sys.exit(main())
