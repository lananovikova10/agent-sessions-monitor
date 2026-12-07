import json
import os
import tempfile
import unittest

import helpers  # noqa: F401
import agents
import bughunt
import guard
import orchestrator

CFG = {"status": {"todo": "Todo", "backlog": "Backlog"}, "loop": {"skip_labels": ["needs-decision", "needs-human"]}}


class OrderCandidates(unittest.TestCase):
    def test_todo_first_then_priority_then_oldest(self):
        cands = [
            {"id": "A", "status": "Backlog", "priority": 3, "labels": [], "created_at": "2026-01-01"},
            {"id": "B", "status": "Backlog", "priority": 2, "labels": [], "created_at": "2026-01-03"},
            {"id": "C", "status": "Todo", "priority": 4, "labels": [], "created_at": "2026-01-05"},
            {"id": "D", "status": "Backlog", "priority": 0, "labels": [], "created_at": "2025-01-01"},
            {"id": "E", "status": "Backlog", "priority": 2, "labels": [], "created_at": "2026-01-02"},
            {"id": "F", "status": "In Progress", "priority": 1, "labels": []},
            {"id": "G", "status": "Backlog", "priority": 1, "labels": ["needs-decision"]},
            {"id": "H", "status": "Backlog", "priority": 1, "labels": []},
        ]
        got = [c["id"] for c in orchestrator.order_candidates(cands, CFG, exclude={"H"})]
        self.assertEqual(got, ["C", "E", "B", "A", "D"])

    def test_blocked_until_blocker_is_done(self):
        cfg = {**CFG, "status": {**CFG["status"], "done": "Done", "canceled": "Canceled"}}
        cands = [{"id": "X", "status": "Backlog", "priority": 2, "labels": [], "blocked_by": ["Y"]},
                 {"id": "Y", "status": "Backlog", "priority": 3, "labels": []}]
        self.assertEqual([c["id"] for c in orchestrator.order_candidates(cands, cfg, set())], ["Y"])
        cands[1]["status"] = "Done"
        self.assertEqual([c["id"] for c in orchestrator.order_candidates(cands, cfg, set())], ["X"])


class Review(unittest.TestCase):
    def test_blocking(self):
        self.assertTrue(orchestrator.blocking({"verdict": "request_changes", "comments": []}))
        self.assertTrue(orchestrator.blocking({"verdict": "approve", "comments": [{"severity": "must"}]}))
        self.assertFalse(orchestrator.blocking({"verdict": "approve", "comments": [{"severity": "nit"}]}))

    def test_feedback_lists_comments(self):
        text = orchestrator.review_feedback({"summary": "S", "comments": [
            {"severity": "must", "path": "a.py", "line": 3, "body": "fix"}]})
        self.assertIn("[must] a.py:3: fix", text)


class Hunt(unittest.TestCase):
    HUNT = {"summary": "Tested.", "scenarios": [{"name": "load", "result": "pass"},
                                                {"name": "copy", "result": "fail", "note": "no feedback"}],
            "regressions": [{"title": "Copy broken", "severity": "high", "steps": "s", "expected": "e",
                             "actual": "a"}, {"title": "Pixel", "severity": "low", "steps": "s", "expected": "e",
                                              "actual": "a"}], "reported": []}

    def test_feedback(self):
        text = orchestrator.hunt_feedback(self.HUNT)
        self.assertIn("1/2 scenarios passed", text)
        self.assertIn("[high] regression: Copy broken", text)
        self.assertIn("did not run", orchestrator.hunt_feedback(None))

    def test_skipped_core(self):
        h = {"scenarios": [{"name": "4 Flight log", "result": "skip"}, {"name": "7. Radar", "result": "skip"},
                           {"name": "10 LAN-5: Holding", "result": "skip"}, {"name": "11 States", "result": "skip"},
                           {"name": "Extra check", "result": "skip"}, {"name": "2 Board", "result": "pass"}]}
        self.assertEqual(orchestrator.skipped_core(h), ["4 Flight log", "7. Radar", "11 States"])
        self.assertEqual(orchestrator.skipped_core(None), [])

    def test_only_high_and_medium_block(self):
        self.assertEqual([r["title"] for r in orchestrator.blocking_regressions(self.HUNT)], ["Copy broken"])

    def test_public_line_has_counts_only(self):
        line = orchestrator.hunt_public_line(self.HUNT)
        self.assertIn("1/2 scenarios passed, 2 regressions", line)
        self.assertNotIn("Copy broken", line)
        self.assertEqual(orchestrator.hunt_public_line(None), "")

    def test_touches_ui(self):
        self.assertTrue(bughunt.touches_ui(["monitor/render.py"]))
        self.assertFalse(bughunt.touches_ui(["tests/test_x.py", "README.md"]))

    def test_resolve_shot_stays_in_run_folder(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "shots"))
            open(os.path.join(d, "shots", "bug.png"), "wb").close()
            self.assertEqual(bughunt.resolve_shot(d, "../../etc/bug.png"), os.path.join(d, "shots", "bug.png"))
            self.assertIsNone(bughunt.resolve_shot(d, "/etc/passwd"))
            self.assertIsNone(bughunt.resolve_shot(d, None))

    def test_mcp_config_is_local_only_and_isolated(self):
        with tempfile.TemporaryDirectory() as d:
            with open(bughunt.mcp_config(d, 4321, "@playwright/mcp@0.0.86")) as fh:
                args = json.load(fh)["mcpServers"][bughunt.BROWSER]["args"]
        self.assertIn("--headless", args)
        self.assertIn("--isolated", args)
        origins = args[args.index("--allowed-origins") + 1]
        self.assertTrue(origins.startswith("http://127.0.0.1:4321;"))


class Forbidden(unittest.TestCase):
    REFUSED = [
        "git push --force origin afcc/lan-5", "git push -f origin afcc/x", "git push --force-with-lease origin x",
        "git push origin +afcc/x", "git push origin main", "git push --quiet origin HEAD:main",
        "git push origin HEAD:refs/heads/main", "git push origin --delete release-20261207-215113",
        "git push origin :refs/tags/release-1", "git rebase origin/main", "git reset --hard HEAD~1",
        "git commit --amend -m x", "git tag -d release-1", "gh repo delete lananovikova10/x --yes",
        "gh release delete release-1", "gh api -X DELETE repos/o/r", "gh api --method DELETE repos/o/r/releases/1",
        "gh api -X PUT repos/o/r/rulesets/1", "gh api repos/o/r/branches/main/protection",
        "gh pr merge 3 --repo o/r --squash --match-head-commit abc",
    ]
    ALLOWED = [
        "git push --quiet -u origin HEAD:refs/heads/afcc/lan-5", "git push --quiet origin --delete afcc/lan-5",
        "git push --quiet origin release-20261207-215113", "git fetch --quiet origin",
        "git worktree remove --force /tmp/x", "git reset --soft origin/afcc/lan-5", "git merge --ff-only origin/main",
        "gh label create needs-human --force", "gh api -X POST repos/o/r/statuses/abc -f state=success",
        "gh api repos/o/r/commits/abc/check-runs?per_page=100", "gh release create release-1 --notes-file -",
    ]

    def test_refused(self):
        import gitops
        for cmd in self.REFUSED:
            with self.assertRaises(gitops.GitError, msg=cmd):
                gitops.refuse_forbidden(cmd.split())

    def test_allowed(self):
        import gitops
        for cmd in self.ALLOWED:
            gitops.refuse_forbidden(cmd.split())


class CiVerdict(unittest.TestCase):
    def test_verdicts(self):
        import gitops
        gha = {"slug": "github-actions"}
        self.assertEqual(gitops.ci_verdict([]), "pending")
        self.assertEqual(gitops.ci_verdict([{"app": gha, "status": "in_progress"}]), "pending")
        self.assertEqual(gitops.ci_verdict([{"app": gha, "status": "completed", "conclusion": "success"}]), "pass")
        self.assertEqual(gitops.ci_verdict([{"app": gha, "status": "completed", "conclusion": "success"},
                                            {"app": gha, "status": "completed", "conclusion": "failure"}]), "fail")

    def test_other_apps_are_ignored(self):
        import gitops
        runs = [{"app": {"slug": "github-actions"}, "status": "completed", "conclusion": "success"},
                {"app": {"slug": "netlify"}, "status": "queued"}]
        self.assertEqual(gitops.ci_verdict(runs), "pass")
        self.assertEqual(gitops.ci_verdict(runs[1:]), "pending")


class Transient(unittest.TestCase):
    def test_network_and_api_blips_are_transient(self):
        import gitops
        for msg in ("fatal: unable to access 'https://github.com/o/r.git/': Could not resolve host: github.com",
                    "clerk agent failed (success): API Error: 502 local proxy: upstream request failed",
                    "HTTP 503: Service Unavailable", "API rate limit exceeded"):
            self.assertTrue(gitops.is_transient(msg), msg)

    def test_real_failures_are_not(self):
        import gitops
        for msg in ("CONFLICT (content): Merge conflict in monitor/render.py", "fatal: not a git repository",
                    "developer agent failed (error_max_budget_usd)",
                    "developer agent ran out of its 60-minute time limit"):
            self.assertFalse(gitops.is_transient(msg), msg)


class Fixtures(unittest.TestCase):
    def test_every_fixture_session_shows_its_state(self):
        import shutil
        import sys
        import fixtures
        with tempfile.TemporaryDirectory() as out:
            res = fixtures.build(helpers.ROOT, out, "fx", sys.executable or shutil.which("python3"))
            self.assertEqual(res["sweep"]["exit"], 0, res["sweep"]["output"])
            self.assertEqual(res["menubar"]["exit"], 0)
            got = {k[:39]: v for k, v in res["collected_states"].items()}
            for name, state in res["expected_states"].items():
                self.assertEqual(got.get(name[:39]), state, name)
            with open(os.path.join(out, "site", "fx", "index.html")) as fh:
                page = fh.read()
            body = page[:page.index("<script>")]
            self.assertNotIn("<img src=x", body)
            self.assertNotIn(os.path.expanduser("~"), page)


class Guard(unittest.TestCase):
    def test_protected_paths(self):
        files = ["loop/orchestrator.py", "monitor/render.py", ".github/workflows/ci.yml", "run-loop.sh"]
        bad = guard.protected_changes(files, ["loop/", ".github/", "run-loop.sh"])
        self.assertEqual(bad, ["loop/orchestrator.py", ".github/workflows/ci.yml", "run-loop.sh"])

    def test_find_private_is_case_insensitive(self):
        self.assertEqual(guard.find_private("see Secret-Project-42 here", ["secret-project-42", "other"]),
                         ["secret-project-42"])


class Schemas(unittest.TestCase):
    def test_schemas_serialize(self):
        for name in dir(agents):
            if name.endswith("_SCHEMA"):
                self.assertEqual(json.loads(json.dumps(getattr(agents, name)))["type"], "object")

    def test_every_role_has_a_prompt(self):
        for role in ("coordinator", "clerk", "uploader", "developer", "reviewer", "bughunter", "postrelease"):
            self.assertTrue(agents.prompt(role).strip(), role)

    def test_developer_cannot_push(self):
        self.assertFalse([t for t in agents.DEV_TOOLS if "push" in t or "gh " in t])


if __name__ == "__main__":
    unittest.main()
