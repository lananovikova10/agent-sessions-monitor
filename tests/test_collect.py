import json
import os
import tempfile
import time
import unittest

import helpers  # noqa: F401
import collect

NOW = 1_800_000_000.0


def session(**kw):
    s = {"kind": "claude", "found": True, "process": "running", "agent_status": "idle", "pending": [],
         "last_activity_ts": NOW - 60, "last_assistant": "Done.", "last_user_ts": NOW - 120, "pr_links": []}
    s.update(kw)
    return s


class EndsWithQuestion(unittest.TestCase):
    def test_question_mark_at_end(self):
        self.assertTrue(collect._ends_with_question("I changed the parser. Should I also update the docs?"))

    def test_question_phrase_without_mark(self):
        self.assertTrue(collect._ends_with_question("Tests pass. Let me know if you want a PR."))

    def test_question_mark_inside_code_or_url_is_ignored(self):
        self.assertFalse(collect._ends_with_question("Fixed `foo?` and https://example.com/a?b=1"))
        self.assertFalse(collect._ends_with_question("Done.\n```\nx = y ? 1 : 2\n```"))

    def test_statement(self):
        self.assertFalse(collect._ends_with_question("All tests pass and the change is committed."))

    def test_question_answered_in_the_same_message(self):
        self.assertFalse(collect._ends_with_question("Why did it fail? Because the build path was wrong. Fixed now."))

    def test_question_followed_by_options(self):
        self.assertTrue(collect._ends_with_question("Which approach do you prefer?\n\n1. Retry\n2. Skip"))
        self.assertTrue(collect._ends_with_question("Which approach?\n- **Retry**\n- **Skip**"))

    def test_question_to_the_user_followed_by_a_note(self):
        self.assertTrue(collect._ends_with_question("Done. Want me to open a PR? Tests pass locally."))

    def test_go_ahead_questions_followed_by_a_note(self):
        for text in ("Ready to merge? Tests pass.", "Can we ship it? CI is green.",
                     "Does this look right? Summary below.", "OK to proceed? I'll wait.",
                     "Is this fine? The rest is unchanged."):
            with self.subTest(text=text):
                self.assertTrue(collect._ends_with_question(text))

    def test_earlier_question_to_the_user_counts(self):
        self.assertTrue(collect._ends_with_question("Want me to open a PR? Also, why did CI fail? Because of a flaky test."))


class Classify(unittest.TestCase):
    def state(self, **kw):
        return collect.classify(session(**kw), NOW)[0]

    def test_not_found(self):
        self.assertEqual(self.state(found=False, process="none"), "not_found")

    def test_ended_when_process_exited(self):
        self.assertEqual(self.state(process="exited"), "ended")

    def test_blocked_on_asking_tool(self):
        self.assertEqual(self.state(pending=[{"tool": "AskUserQuestion", "since": NOW - 10}]), "blocked")

    def test_blocked_on_long_pending_short_tool(self):
        self.assertEqual(self.state(agent_status="busy", pending=[{"tool": "Edit", "since": NOW - 600}]), "blocked")

    def test_working(self):
        self.assertEqual(self.state(agent_status="busy"), "working")

    def test_stalled(self):
        self.assertEqual(self.state(agent_status="busy", last_activity_ts=NOW - 45 * 60), "stalled")

    def test_question(self):
        self.assertEqual(self.state(last_assistant="Which option do you prefer?"), "question")

    def test_ready_after_pr(self):
        self.assertEqual(self.state(pr_links=[{"url": "https://github.com/o/r/pull/1", "ts": NOW - 30}]), "ready")

    def test_dormant(self):
        self.assertEqual(self.state(last_activity_ts=NOW - 3 * 86400), "dormant")

    def test_interrupted_is_your_turn(self):
        self.assertEqual(self.state(interrupted=True), "your_turn")

    def test_your_turn(self):
        self.assertEqual(self.state(), "your_turn")

    def test_long_bash_without_hooks_is_working(self):
        self.assertEqual(self.state(agent_status="busy", last_activity_ts=NOW - 10 * 60,
                                    pending=[{"tool": "Bash", "since": NOW - 10 * 60}]), "working")


class ClassifyWithHooks(unittest.TestCase):
    BASH = [{"tool": "Bash", "since": NOW - 25 * 60, "summary": "rm -rf build/"}]

    def classify(self, events, **kw):
        kw = {"agent_status": "busy", "last_activity_ts": NOW - 25 * 60, "pending": self.BASH} | kw
        return collect.classify(session(hook_events=events, **kw), NOW)

    def test_permission_prompt_on_bash_is_blocked(self):
        state, reason = self.classify({"permission": {"ts": NOW - 25 * 60 + 2, "message": "Needs permission"}})
        self.assertEqual(state, "blocked")
        self.assertIn("Bash", reason)
        self.assertIn("rm -rf build/", reason)

    def test_permission_prompt_within_a_minute(self):
        state, _ = self.classify({"permission": {"ts": NOW - 20}}, last_activity_ts=NOW - 25,
                                 pending=[{"tool": "Bash", "since": NOW - 25}])
        self.assertEqual(state, "blocked")

    def test_permission_event_older_than_transcript_is_ignored(self):
        state, _ = self.classify({"permission": {"ts": NOW - 30 * 60}}, last_activity_ts=NOW - 60,
                                 pending=[{"tool": "Bash", "since": NOW - 60}])
        self.assertEqual(state, "working")

    def test_ten_minute_test_run_is_not_blocked(self):
        state, _ = self.classify({"stop": {"ts": NOW - 3600}}, last_activity_ts=NOW - 10 * 60,
                                 pending=[{"tool": "Bash", "since": NOW - 10 * 60, "summary": "make test"}])
        self.assertEqual(state, "working")

    def test_stop_event_means_your_turn_not_stalled(self):
        state, _ = self.classify({"stop": {"ts": NOW - 25 * 60 + 1}}, pending=[])
        self.assertEqual(state, "your_turn")

    def test_elicitation_is_blocked(self):
        state, _ = self.classify({"asking": {"ts": NOW - 60}}, pending=[])
        self.assertEqual(state, "blocked")

    def test_later_tool_call_line_does_not_drop_the_prompt(self):
        state, _ = self.classify({"permission": {"ts": NOW - 60}}, last_activity_ts=NOW - 50, last_reply_ts=NOW - 70,
                                 pending=[{"tool": "Bash", "since": NOW - 70}, {"tool": "Read", "since": NOW - 50}])
        self.assertEqual(state, "blocked")

    def test_tool_result_after_the_prompt_drops_it(self):
        state, _ = self.classify({"permission": {"ts": NOW - 60}}, last_activity_ts=NOW - 30, last_reply_ts=NOW - 30,
                                 pending=[{"tool": "Bash", "since": NOW - 70}])
        self.assertEqual(state, "working")

    def test_reason_names_the_tool_waiting_for_permission(self):
        _, reason = self.classify({"permission": {"ts": NOW - 60}}, last_activity_ts=NOW - 30, last_reply_ts=NOW - 600,
                                  pending=[{"tool": "Bash", "since": NOW - 600, "summary": "make test"},
                                           {"tool": "Edit", "since": NOW - 65, "summary": "edit config"},
                                           {"tool": "Read", "since": NOW - 30}])
        self.assertIn("Edit", reason)

    def test_exited_process_ignores_events(self):
        state, _ = self.classify({"permission": {"ts": NOW}}, process="exited")
        self.assertEqual(state, "ended")


class Fingerprint(unittest.TestCase):
    def test_changes_with_facts(self):
        a = session(state="your_turn", last_user="one")
        b = session(state="your_turn", last_user="two")
        self.assertEqual(collect.fingerprint(a), collect.fingerprint(dict(a)))
        self.assertNotEqual(collect.fingerprint(a), collect.fingerprint(b))


class ClaudeTranscript(unittest.TestCase):
    def test_parse(self):
        ts = lambda off: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - off))
        lines = [
            {"type": "ai-title", "aiTitle": "Demo task"},
            {"type": "user", "timestamp": ts(300), "cwd": "/tmp/demo-project",
             "message": {"content": "Please fix the login bug"}},
            {"type": "assistant", "timestamp": ts(200), "message": {"content": [
                {"type": "text", "text": "Looking into it."},
                {"type": "tool_use", "id": "t1", "name": "Read", "input": {"description": "read file"}},
                {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "make test"}}]}},
            {"type": "user", "timestamp": ts(150), "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
            {"type": "assistant", "timestamp": ts(120), "message": {"content": [
                {"type": "tool_use", "id": "t3", "name": "Edit", "input": {"description": "edit file"}}]}},
            {"type": "pr-link", "prUrl": "https://github.com/demo/repo/pull/7", "prNumber": 7,
             "prRepository": "demo/repo", "timestamp": ts(100)},
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            fh.write("\n".join(json.dumps(x) for x in lines) + "\nnot json\n")
        try:
            facts = collect._parse_claude_transcript(fh.name)
        finally:
            os.unlink(fh.name)
        self.assertEqual(facts["title"], "Demo task")
        self.assertEqual(facts["last_user"], "Please fix the login bug")
        self.assertEqual(facts["last_assistant"], "Looking into it.")
        self.assertEqual([p["tool"] for p in facts["pending"]], ["Bash", "Edit"])
        self.assertEqual(facts["last_activity_ts"], NOW - 120)
        self.assertEqual(facts["last_reply_ts"], NOW - 150)  # the tool-call-only line can't answer a prompt
        self.assertEqual(facts["pr_links"][0]["number"], 7)

    def test_rename_beats_ai_title(self):
        lines = [{"type": "ai-title", "aiTitle": "Demo task"}, {"type": "custom-title", "customTitle": "Login fix"},
                 {"type": "ai-title", "aiTitle": "Later AI title"}]
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            fh.write("\n".join(json.dumps(x) for x in lines) + "\n")
        try:
            facts = collect._parse_claude_transcript(fh.name)
        finally:
            os.unlink(fh.name)
        self.assertEqual((facts["custom_title"], facts["title"]), ("Login fix", "Later AI title"))


class DisplayName(unittest.TestCase):
    def test_title_beats_registry_name(self):
        s = {"kind": "claude", "name": "demo-project-6d", "title": "Add dark mode to settings", "session_id": "6d0a"}
        self.assertEqual(collect._display_name(s, {"name": "demo-project-6d"}), "Add dark mode to settings")

    def test_registry_name_without_title(self):
        s = {"kind": "claude", "name": "demo-project-6d", "title": None, "session_id": "6d0a"}
        self.assertEqual(collect._display_name(s, {}), "demo-project-6d")

    def test_project_and_id_as_last_resort(self):
        s = {"kind": "claude", "name": "6d0a1234", "session_id": "6d0a1234", "cwd": "/tmp/demo-project"}
        self.assertEqual(collect._display_name(s, {}), "demo-project-6d0a")

    def test_long_title_is_clipped(self):
        s = {"kind": "codex", "title": "Fix the login bug   in the\nsign-in form and add tests for it", "session_id": "x"}
        name = collect._display_name(s, {})
        self.assertEqual(len(name), 40)
        self.assertTrue(name.startswith("Fix the login bug in the sign-in form"))

    def test_desktop_title_beats_ai_title_and_registry_name(self):
        with tempfile.TemporaryDirectory() as home:
            old = collect.CLAUDE_DIR
            collect.CLAUDE_DIR = home
            try:
                proj = os.path.join(home, "projects", "-tmp-demo-project")
                os.makedirs(proj)
                with open(os.path.join(proj, "s1.jsonl"), "w") as fh:
                    fh.write(json.dumps({"type": "ai-title", "aiTitle": "Demo task"}) + "\n")
                registry = [{"sessionId": "s1", "name": "demo-project-s1", "cwd": "/tmp/demo-project", "pid": 0}]
                s = collect.collect_claude({"id": "s1", "name": "demo-project-s1", "title": "Fix login bug"}, registry)
                self.assertEqual(s["title"], "Fix login bug")
                s = collect.collect_claude({"id": "s1", "name": "demo-project-s1"}, registry)
                self.assertEqual(s["title"], "Demo task")
                self.assertEqual(collect._display_name(s, {"name": "demo-project-s1"}), "Demo task")
            finally:
                collect.CLAUDE_DIR = old


class WaitingSince(unittest.TestCase):
    def test_your_turn_counts_from_the_agents_last_message(self):
        s = session(state="your_turn", last_assistant_ts=NOW - 7800, last_activity_ts=NOW - 60)  # /cost ran after
        self.assertEqual(collect.waiting_since(s), NOW - 7800)

    def test_falls_back_to_last_activity(self):
        self.assertEqual(collect.waiting_since(session(state="question")), NOW - 60)

    def test_blocked_uses_a_newer_permission_event(self):
        s = session(state="blocked", last_activity_ts=NOW - 300, hook_events={"permission": {"ts": NOW - 200}})
        self.assertEqual(collect.waiting_since(s), NOW - 200)
        s = session(state="blocked", last_activity_ts=NOW - 300, hook_events={"permission": {"ts": NOW - 900}})
        self.assertEqual(collect.waiting_since(s), NOW - 300)

    def test_none_when_not_waiting_on_you(self):
        for state in ("working", "dormant", "ended", "not_found"):
            self.assertIsNone(collect.waiting_since(session(state=state, last_assistant_ts=NOW - 60)))


class Clip(unittest.TestCase):
    def test_clip_and_tail_clip(self):
        self.assertEqual(collect._clip("abcdef", 4), "abc…")
        self.assertEqual(collect._tail_clip("abcdef", 4), "…def")
        self.assertEqual(collect._clip(None), "")


if __name__ == "__main__":
    unittest.main()
