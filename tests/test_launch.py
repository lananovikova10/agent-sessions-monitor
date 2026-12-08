import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import helpers  # noqa: F401
import launch
import menubar
import render
import sources


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(content if isinstance(content, str) else json.dumps(content))
    return path


class ResumeCommands(unittest.TestCase):
    def test_changes_to_the_folder_and_quotes(self):
        self.assertEqual(sources.resume_cmd("droid --resume", "abc-123", "/tmp/demo project"),
                         "cd '/tmp/demo project' && droid --resume abc-123")
        self.assertEqual(sources.resume_cmd("codex resume", "abc"), "codex resume abc")
        self.assertEqual(sources.resume_cmd("codex resume", "x; touch /tmp/oops"), "codex resume 'x; touch /tmp/oops'")
        self.assertIsNone(sources.resume_cmd("codex resume", None, "/tmp/demo"))

    def test_file_based_sessions(self):
        with tempfile.TemporaryDirectory() as d:
            factory = write(os.path.join(d, "factory", "proj", "f-1.jsonl"), "\n".join(json.dumps(x) for x in [
                {"type": "session_start", "cwd": "/tmp/demo-project", "title": "Fix login bug"},
                {"type": "message", "message": {"role": "user", "content": "Fix the login bug"}}]))
            gemini = write(os.path.join(d, "gemini", "h1", "chats", "session-2026-01-01-abcd.json"),
                           {"sessionId": "g-uuid-1", "messages": [{"type": "user", "content": "Add a test"}]})
            write(os.path.join(d, "gemini", "h1", ".project_root"), "/tmp/demo-project\n")
            cursor = write(os.path.join(d, "cursor", "h2", "c-9", "meta.json"), {"cwd": "/tmp/demo-project"})
            write(os.path.join(d, "cursor", "h2", "c-9", "prompt_history.json"), ["Rename the module"])
            junie = write(os.path.join(d, "junie", "j-1", "transcript.md"), "## User\nFix the login bug\n")
            cases = [("factory", "f-1", factory, "cd /tmp/demo-project && droid --resume f-1"),
                     ("gemini", "session-2026-01-01-abcd", gemini, "cd /tmp/demo-project && gemini --resume g-uuid-1"),
                     ("cursor", "c-9", cursor, "cd /tmp/demo-project && cursor-agent --resume c-9"),
                     ("junie", "j-1", junie, None)]
            for kind, sid, path, want in cases:
                with self.subTest(kind=kind):
                    facts = sources.read_file_session({"kind": kind, "id": sid, "path": path})
                    self.assertEqual(facts["resume_cmd"], want)

    def test_gemini_without_session_id_has_no_command(self):
        with tempfile.TemporaryDirectory() as d:
            path = write(os.path.join(d, "h1", "chats", "session-x.json"), {"messages": [{"type": "user", "content": "Hi"}]})
            self.assertIsNone(sources.read_file_session({"kind": "gemini", "id": "session-x", "path": path})["resume_cmd"])

    def test_air_tasks_link_their_web_page(self):
        tasks = [{"id": "t1", "status": "running", "title": "Demo task", "webUrl": "https://example.com/tasks/t1"},
                 {"id": "t2", "status": "running", "title": "Other task", "url": "file:///etc/hosts"}]
        with tempfile.NamedTemporaryFile() as exe, mock.patch.object(sources.shutil, "which", return_value=exe.name), \
                mock.patch.object(sources.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps(tasks), stderr="")):
            entries, note = sources.discover_air(86400)
        self.assertIsNone(note)
        facts = {e["id"]: e["facts"] for e in entries}
        self.assertEqual(facts["t1"]["web_url"], "https://example.com/tasks/t1")
        self.assertIsNone(facts["t2"]["web_url"])
        self.assertEqual(facts["t1"]["resume_cmd"], "aircli cloud status t1")


def session(**kw):
    s = {"key": "claude:a1", "kind": "claude", "name": "demo-project", "app": "CLI", "process": "exited",
         "resume_cmd": "cd /tmp/demo-project && claude --resume a1"}
    s.update(kw)
    return s


class Plan(unittest.TestCase):
    def test_how_each_session_opens(self):
        self.assertEqual(launch.plan(session()), "terminal")
        self.assertEqual(launch.plan(session(process="running", pid=42)), "show")
        self.assertEqual(launch.plan(session(kind="air", web_url="https://example.com/t/1")), "web")
        self.assertEqual(launch.plan(session(kind="air", web_url="javascript:alert(1)")), "terminal")
        self.assertIsNone(launch.plan(session(kind="junie", resume_cmd=None)))

    def test_terminal_setting(self):
        self.assertEqual(launch.terminal_app("Terminal"), "Terminal")
        self.assertEqual(launch.terminal_app("iTerm"), "iTerm")
        with mock.patch.object(launch.os.path, "isdir", return_value=False):
            self.assertEqual(launch.terminal_app(None), "Terminal")


class OpenSession(unittest.TestCase):
    def run_open(self, s, outputs=(), iterm=False, terminal=None):
        calls = []
        outputs = list(outputs)

        def run(cmd, **kw):
            calls.append(cmd)
            return SimpleNamespace(stdout=outputs.pop(0) if outputs else "", returncode=0)
        with mock.patch.object(launch.subprocess, "run", run), \
                mock.patch.object(launch.os.path, "isdir", return_value=iterm):
            done = launch.open_session(s, terminal)
        return done, calls

    def test_new_terminal_window_gets_the_command_as_an_argument(self):
        done, calls = self.run_open(session(), terminal="Terminal")
        self.assertEqual(done, "terminal")
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        self.assertEqual(cmd[0], "osascript")
        self.assertIn('tell application "Terminal"', cmd[2])
        self.assertNotIn("claude --resume", cmd[2])  # never spliced into the script
        self.assertEqual(cmd[-2:], ["--", "cd /tmp/demo-project && claude --resume a1"])

    def test_iterm_when_installed(self):
        _, calls = self.run_open(session(), iterm=True)
        self.assertIn('tell application "iTerm"', calls[0][2])

    def test_web_page(self):
        done, calls = self.run_open(session(kind="air", web_url="https://example.com/t/1"))
        self.assertEqual(done, "web")
        self.assertEqual(calls, [["open", "https://example.com/t/1"]])

    def test_running_session_is_shown_in_its_tab_not_started_again(self):
        done, calls = self.run_open(session(process="running", pid=42), outputs=["ttys004", "yes"])
        self.assertEqual(done, "show")
        self.assertEqual(calls[0], ["ps", "-o", "tty=", "-p", "42"])
        self.assertEqual(calls[1][-2:], ["--", "/dev/ttys004"])
        self.assertEqual(len(calls), 2)
        self.assertFalse(any("claude --resume" in " ".join(c) for c in calls))

    def test_running_session_in_an_app_brings_the_app_forward(self):
        done, calls = self.run_open(session(process="running", pid=42, app="Claude desktop"), outputs=["??"])
        self.assertEqual(done, "show")
        self.assertEqual(calls[-1], ["open", "-a", "Claude"])

    def test_running_session_not_found_only_notifies(self):
        done, calls = self.run_open(session(process="running", pid=42, app="IDE / SDK"), outputs=["ttys004", "no"])
        self.assertIsNone(done)
        self.assertIn("display notification", calls[-1][2])
        self.assertFalse(any("claude --resume" in " ".join(c) for c in calls))

    def test_nothing_to_open(self):
        done, calls = self.run_open(session(kind="junie", resume_cmd=None))
        self.assertIsNone(done)
        self.assertEqual(calls, [])


class MenuLinks(unittest.TestCase):
    def test_open_item(self):
        self.assertIn("--open", menubar.open_item(session()))
        self.assertIn("refresh=", menubar.action("x", "--sweep"))
        self.assertNotIn("refresh=", menubar.open_item(session()))
        web = menubar.open_item(session(kind="air", web_url="https://example.com/t/1"))
        self.assertIn("href=https://example.com/t/1", web)
        self.assertIsNone(menubar.open_item(session(kind="junie", resume_cmd=None)))

    def test_show_opens_the_dashboard_at_the_strip(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(menubar, "DASHBOARD", os.path.join(d, "dashboard", "index.html")), \
                mock.patch.object(menubar.subprocess, "run") as run:
            menubar.show("claude:a1")
            page = os.path.join(d, "dashboard", "show.html")
            with open(page) as fh:
                html = fh.read()
        self.assertEqual(run.call_args[0][0], ["open", page])
        self.assertIn('location.replace("index.html#strip-claude:a1")', html)
        self.assertIn('url=index.html#strip-claude:a1', html)

    def test_menu_rows_link_to_their_strip(self):
        s = session(state="ended", reason="The process exited.", fingerprint="f1", last_activity_ts=None,
                    cwd="/tmp/demo-project", pr_links=[])
        with mock.patch.object(menubar, "snapshot", return_value=([s], {}, {})), \
                mock.patch.object(menubar, "write_page"), mock.patch.object(menubar, "request_advice", return_value=[]):
            out = menubar.menu()
        row = next(x for x in out.splitlines() if x.startswith("demo-project"))
        self.assertIn("--show", row)
        self.assertIn("claude:a1", row)
        self.assertIn("--Open in a new terminal window", out)


class DashboardLinks(unittest.TestCase):
    def render(self, s):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "index.html")
            render.render([s], {}, out, checked_at=1_800_000_000)
            with open(out) as fh:
                return fh.read()

    def test_strip_anchor_and_air_page(self):
        s = session(kind="air", key="air:t1", state="working", reason="Running.", fingerprint="f",
                    web_url="https://example.com/t/1", resume_cmd="aircli cloud status t1")
        page = self.render(s)
        self.assertIn('id="strip-air:t1"', page)
        self.assertIn('href="https://example.com/t/1"', page)
        self.assertIn("Open task page", page)

    def test_no_link_for_other_schemes(self):
        page = self.render(session(state="ended", reason="Exited.", fingerprint="f", web_url="file:///etc/hosts"))
        self.assertNotIn("file:///etc/hosts", page)


if __name__ == "__main__":
    unittest.main()
