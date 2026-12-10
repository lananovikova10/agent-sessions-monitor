import json
import os
import tempfile
import time
import unittest
from unittest import mock

import helpers  # noqa: F401
import advise
import menubar
import sources


class Menubar(unittest.TestCase):
    def test_clean_removes_swiftbar_separators(self):
        self.assertEqual(menubar.clean("a | b\n`c`"), "a │ b c")

    def test_line_quotes_params_with_spaces(self):
        self.assertEqual(menubar.line("Hi", color="red"), "Hi | color=red")
        self.assertEqual(menubar.line("Hi", tooltip='say "x"'), "Hi | tooltip=\"say 'x'\"")

    def test_ago(self):
        self.assertEqual(menubar.ago(None, 100), "no activity")
        self.assertEqual(menubar.ago(100, 110), "just now")
        self.assertEqual(menubar.ago(0.001, 3 * 86400), "3 days ago")


NOW = 1_800_000_000.0


def live(key, state, fp, idle_s=600, kind="claude"):
    return {"key": key, "kind": kind, "state": state, "name": key, "fingerprint": fp, "reason": "Turn finished.",
            "last_activity_ts": NOW - idle_s}


class DueForAdvice(unittest.TestCase):
    def test_only_sessions_that_need_you_with_outdated_advice(self):
        sessions = [live("a", "question", "f1"), live("b", "working", "f2"), live("c", "your_turn", "f3"),
                    live("d", "your_turn", "f4", idle_s=30), live("e", "question", "f5", kind="air"),
                    live("f", "your_turn", "f6"), live("g", "dormant", "f7")]
        advice = {"a": {"fingerprint": "old"}, "c": {"fingerprint": "f3"}}
        asked = {"f": "f6"}
        # b works, c's advice matches, d is too recent, e is Air, f was already asked for, g is dormant
        self.assertEqual(menubar.due_for_advice(sessions, advice, asked, NOW), ["a"])

    def test_batch_is_capped(self):
        sessions = [live(f"s{i}", "your_turn", f"f{i}") for i in range(9)]
        self.assertEqual(len(menubar.due_for_advice(sessions, {}, {}, NOW)), menubar.ADVICE_BATCH)


class LiveTick(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        state = os.path.join(self.dir.name, "state")
        os.makedirs(state)
        self.patches = [mock.patch.object(menubar, "STATE_DIR", state),
                        mock.patch.object(menubar, "ASKED", os.path.join(state, "advice-asked.json")),
                        mock.patch.object(menubar, "ADVISE_LOCK", os.path.join(state, "advise.lock")),
                        mock.patch.object(menubar, "DASHBOARD", os.path.join(self.dir.name, "dashboard", "index.html")),
                        mock.patch.object(menubar, "_config", lambda: {"monitor": {}})]
        for p in self.patches:
            p.start()
        self.state = state

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def test_no_advice_requests_outside_the_plugin(self):
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(menubar.subprocess, "Popen") as popen:
            for k in ("AFCC_MENUBAR", "SWIFTBAR_PLUGIN_PATH"):
                os.environ.pop(k, None)
            self.assertEqual(menubar.request_advice([live("a", "question", "f1")], {}, NOW), [])
            popen.assert_not_called()

    def test_plugin_wrapper_sets_the_flag(self):
        with open(os.path.join(helpers.ROOT, "menubar", "afcc.1m.sh")) as fh:
            self.assertIn("export AFCC_MENUBAR=1", fh.read())

    def test_request_starts_one_job_and_remembers_it(self):
        sessions = [live("a", "question", "f1")]
        with mock.patch.dict(os.environ, {"AFCC_MENUBAR": "1"}), mock.patch.object(menubar.subprocess, "Popen") as popen, \
                mock.patch.object(menubar, "ROOT", self.dir.name):
            self.assertEqual(menubar.request_advice(sessions, {}, NOW), ["a"])
            self.assertEqual(menubar.request_advice(sessions, {}, NOW), [])  # asked already for these facts
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(popen.call_args[0][0][-2:], ["--advise", "a"])

    def test_advise_now_merges_advice_and_renders_the_page(self):
        with open(os.path.join(self.state, "advice.json"), "w") as fh:
            json.dump({"other": {"fingerprint": "x", "headline": "Kept"}}, fh)
        sessions = [live("a", "question", "f1")]
        fresh = {"a": {"fingerprint": "f1", "needs_you": True, "urgency": "now", "headline": "Pick a demo database",
                       "next_steps": ["Reply \"use SQLite\""]}}
        reads = []

        def snapshot():  # live states plus whatever advice is on disk at the time
            reads.append(1)
            with open(os.path.join(self.state, "advice.json")) as fh:
                return sessions, json.load(fh), {}
        with mock.patch.object(menubar, "snapshot", snapshot), \
                mock.patch.object(menubar.advise_mod, "advise", lambda todo, cache, **kw: (fresh, None, {"usd": 0.01, "calls": 1})), \
                mock.patch("sys.stdout"):
            menubar.advise_now(["a"])
        self.assertEqual(len(reads), 2)  # states are read again after the advice call
        with open(os.path.join(self.state, "advice.json")) as fh:
            saved = json.load(fh)
        self.assertEqual(set(saved), {"other", "a"})
        with open(menubar.DASHBOARD) as fh:
            self.assertIn("Pick a demo database", fh.read())

    def menu(self, config):
        sessions = [live("a", "blocked", "f1"), live("b", "ended", "f2")]
        with mock.patch.object(menubar, "snapshot", lambda: (sessions, {}, {"notices": ["Demo notice"]})), \
                mock.patch.object(menubar, "_config", lambda: config), \
                mock.patch.dict(os.environ, {"AFCC_MENUBAR": "", "SWIFTBAR_PLUGIN_PATH": ""}):
            return menubar.menu()

    def test_menu_uses_plain_labels(self):
        out = self.menu({"monitor": {}})
        self.assertIn("BLOCKED: NEEDS APPROVAL · 1", out)
        self.assertIn("ENDED · 1", out)
        self.assertIn("Note: Demo notice", out)
        for jargon in ("HOLDING", "OFF FREQUENCY", "NOTAM"):
            self.assertNotIn(jargon, out)
        with open(menubar.DASHBOARD) as fh:  # the page re-rendered by the tick agrees
            self.assertIn("Blocked: needs approval", fh.read())

    def test_menu_follows_the_aviation_theme(self):
        out = self.menu({"monitor": {"theme": "aviation"}})
        self.assertIn("HOLDING · NEEDS YOUR CLEARANCE · 1", out)
        self.assertIn("NOTAM: Demo notice", out)
        with open(menubar.DASHBOARD) as fh:
            self.assertIn("Holding · needs your clearance", fh.read())

    def test_write_page_uses_live_states(self):
        menubar.write_page([live("a", "question", "f1")], {}, {"checked_at": NOW - 3600}, NOW)
        with open(menubar.DASHBOARD) as fh:
            page = fh.read()
        self.assertIn("<title>(1) Agent Flight Control Center</title>", page)
        self.assertIn(f"States <b>{time.strftime('%H:%M', time.localtime(NOW))}</b>", page)


class SaveAdvice(unittest.TestCase):
    def test_merges_with_what_is_on_disk(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "advice.json")
            advise.save_cache(path, {"a": {"headline": "one"}})
            merged = advise.save_cache(path, {"b": {"headline": "two"}})
            self.assertEqual(set(merged), {"a", "b"})
            with open(path) as fh:
                self.assertEqual(json.load(fh), merged)

    def test_newer_advice_on_disk_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "advice.json")
            # the menu bar's job wrote fresh advice while a sweep ran with what it read at its start
            advise.save_cache(path, {"x": {"fingerprint": "new", "generated_at": NOW, "headline": "fresh"}})
            merged = advise.save_cache(path, {
                "x": {"fingerprint": "old", "generated_at": NOW - 3600, "headline": "old", "stale": True},
                "y": {"fingerprint": "y1", "generated_at": NOW - 10, "headline": "other"}})
            self.assertEqual(merged["x"]["headline"], "fresh")
            self.assertEqual(merged["y"]["headline"], "other")
            merged = advise.save_cache(path, {"x": {"fingerprint": "newer", "generated_at": NOW + 60, "headline": "newer"}})
            self.assertEqual(merged["x"]["headline"], "newer")


class Discover(unittest.TestCase):
    def test_pins_and_excludes(self):
        cfg = {"discover": {"enabled": False},
               "session": [{"kind": "claude", "id": "a1", "name": "pinned-one"},
                           {"kind": "claude", "id": "a1", "name": "duplicate"},
                           {"kind": "codex", "id": "b2", "name": "dropped by id"},
                           {"kind": "codex", "id": "c3", "name": "Use skill /something"}],
               "exclude": [{"id": "b2"}, {"name": "Use skill *"}]}
        entries, notices = sources.discover(cfg)
        self.assertEqual([(e["id"], e["name"]) for e in entries], [("a1", "pinned-one")])
        self.assertTrue(entries[0]["pinned"])
        self.assertEqual(notices, [])


if __name__ == "__main__":
    unittest.main()
