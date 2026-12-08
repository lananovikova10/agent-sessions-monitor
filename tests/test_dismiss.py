import datetime
import os
import tempfile
import time
import unittest
from unittest import mock

import helpers  # noqa: F401
import dismiss
import menubar
import render

NOW = 1_800_000_000.0


def sess(key, state="your_turn", fp=None, name=None, kind="claude"):
    return {"key": key, "kind": kind, "state": state, "name": name or key, "fingerprint": fp or f"f-{key}",
            "reason": "Turn finished.", "last_activity_ts": NOW - 600, "cwd": "/tmp/demo-project", "app": "CLI"}


class Dismissals(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "state", "dismissed.json")

    def tearDown(self):
        self.dir.cleanup()

    def held(self, s, now=NOW):
        return dismiss.entry_for(s, dismiss.load(self.path), now)

    def test_nothing_dismissed_by_default(self):
        self.assertIsNone(self.held(sess("a")))

    def test_snooze_for_an_hour(self):
        s = sess("a")
        dismiss.dismiss(self.path, s, "1h", NOW)
        self.assertIn("Snoozed until", self.held(s, NOW + 3599)["label"])
        self.assertIsNone(self.held(s, NOW + 3600))

    def test_snooze_until_tomorrow_morning(self):
        s = sess("a")
        dismiss.dismiss(self.path, s, "tomorrow", NOW)
        until = dismiss.load(self.path)["sessions"]["a"]["until"]
        t = time.localtime(until)
        self.assertEqual((t.tm_hour, t.tm_min), (dismiss.MORNING_HOUR, 0))
        self.assertEqual(datetime.date.fromtimestamp(until), datetime.date.fromtimestamp(NOW) + datetime.timedelta(days=1))

    def test_done_holds_until_the_session_changes(self):
        s = sess("a", fp="one")
        dismiss.dismiss(self.path, s, "done", NOW)
        self.assertEqual(self.held(s)["how"], "done")
        self.assertEqual(self.held(s, NOW + 30 * 86400)["how"], "done")  # no time limit
        self.assertIsNone(self.held(dict(s, fingerprint="two")))       # new activity brings it back

    def test_until_it_changes_uses_the_fingerprint_the_user_saw(self):
        s = sess("a", fp="now")
        dismiss.dismiss(self.path, s, "change", NOW, fingerprint="seen")
        self.assertIsNone(self.held(s))  # it already changed after the menu was drawn
        dismiss.dismiss(self.path, s, "change", NOW, fingerprint="now")
        self.assertEqual(self.held(s)["label"], "Snoozed until it changes")

    def test_mute_covers_every_run_of_an_automation(self):
        dismiss.dismiss(self.path, sess("codex:run-1", name="Daily demo digest", kind="codex"), "mute", NOW)
        self.assertEqual(self.held(sess("codex:run-2", name="Daily demo digest", kind="codex"))["how"], "mute")
        self.assertIsNone(self.held(sess("codex:run-3", name="Other job", kind="codex")))
        self.assertIsNone(self.held(sess("claude:run-4", name="Daily demo digest", kind="claude")))

    def test_undo_brings_it_back(self):
        s = sess("a")
        dismiss.dismiss(self.path, s, "done", NOW)
        dismiss.dismiss(self.path, s, "mute", NOW)
        dismiss.undo(self.path, s)
        self.assertIsNone(self.held(s))

    def test_prune_drops_ended_and_moved_on_entries(self):
        dismiss.dismiss(self.path, sess("old"), "1h", NOW - 7200)
        dismiss.dismiss(self.path, sess("moved", fp="x"), "done", NOW)
        dismiss.dismiss(self.path, sess("gone", fp="y"), "done", NOW)
        data = dismiss.dismiss(self.path, sess("a"), "change", NOW, sessions=[sess("moved", fp="x2")])
        self.assertEqual(set(data["sessions"]), {"gone", "a"})

    def test_apply_sets_and_clears_the_mark(self):
        s = sess("a", fp="one")
        s["dismissed"] = {"how": "done", "label": "old mark"}
        dismiss.apply([s], dismiss.load(self.path), NOW)
        self.assertNotIn("dismissed", s)
        dismiss.dismiss(self.path, s, "done", NOW)
        dismiss.apply([s], dismiss.load(self.path), NOW)
        self.assertEqual(s["dismissed"]["how"], "done")

    def test_unknown_action_is_refused(self):
        with self.assertRaises(ValueError):
            dismiss.dismiss(self.path, sess("a"), "forever", NOW)

    def test_broken_file_reads_as_empty(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as fh:
            fh.write("[not json")
        self.assertEqual(dismiss.load(self.path), {"sessions": {}, "muted": {}})


class NeedsYou(unittest.TestCase):
    def test_dismissed_sessions_dont_need_you(self):
        s = sess("a", state="question", fp="fa")
        s["dismissed"] = {"how": "1h", "label": "Snoozed until Tue 10:00"}
        self.assertFalse(render.needs_you(s, {"fingerprint": "fa", "needs_you": True}))
        self.assertEqual(render.urgency(s, {"fingerprint": "fa", "urgency": "now"}), "later")

    def test_dormant_sessions_dont_need_you_even_if_the_model_says_so(self):
        s = sess("a", state="dormant", fp="fa")
        self.assertFalse(render.needs_you(s, {"fingerprint": "fa", "needs_you": True}))
        self.assertEqual(render.urgency(s, {"fingerprint": "fa", "urgency": "soon"}), "later")

    def test_page_leaves_dismissed_sessions_out_of_the_count(self):
        a, b = sess("a", state="question"), sess("b", state="question")
        b["dismissed"] = {"how": "done", "label": "Done · back on new activity"}
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "index.html")
            render.render([a, b], {}, out, checked_at=NOW)
            with open(out) as fh:
                page = fh.read()
        self.assertIn("<title>(1) Agent Flight Control Center</title>", page)
        self.assertIn("Done · back on new activity", page)


class MenuActions(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        state = os.path.join(self.dir.name, "state")
        os.makedirs(state)
        self.sessions = [sess("a", state="question", fp="one"), sess("b", state="your_turn")]
        self.patches = [mock.patch.object(menubar, "STATE_DIR", state),
                        mock.patch.object(menubar, "DASHBOARD", os.path.join(self.dir.name, "dashboard", "index.html")),
                        mock.patch.object(menubar, "snapshot", self.snapshot),
                        mock.patch.object(menubar, "request_advice", lambda *a: [])]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def snapshot(self):  # live states with the dismissals on disk, as menubar.snapshot does
        sessions = [dict(s) for s in self.sessions]
        dismiss.apply(sessions, dismiss.load(menubar._dismissed_path()), time.time())
        return sessions, {}, {}

    def count(self):
        return menubar.menu().splitlines()[0].split(" | ")[0]

    def test_done_stays_out_of_the_count_until_the_session_changes(self):
        self.assertEqual(self.count(), "2")
        menubar.set_dismissal("done", "a", "one")
        self.assertEqual(self.count(), "1")
        with open(menubar.DASHBOARD) as fh:
            self.assertIn("<title>(1) Agent Flight Control Center</title>", fh.read())
        self.assertEqual(self.count(), "1")
        self.sessions[0]["fingerprint"] = "two"  # new activity
        self.assertEqual(self.count(), "2")

    def test_dismissed_sessions_are_grouped_with_a_way_back(self):
        menubar.set_dismissal("1h", "b")
        text = menubar.menu()
        self.assertIn("DISMISSED · 1", text)
        self.assertIn("--Bring back", text)
        self.assertIn("--undismiss", text)
        menubar.set_dismissal("undo", "b")
        self.assertEqual(self.count(), "2")

    def test_sessions_that_need_you_offer_snooze_done_and_mute(self):
        text = menubar.menu()
        for item in ("----For 1 hour", "----Until tomorrow morning", "----Until it changes",
                     "--Done · hide until new activity", "--Mute automation"):
            self.assertIn(item, text)
        self.assertIn("param3=--dismiss param4=done param5=a param6=one", text)

    def test_unknown_session_is_ignored(self):
        menubar.set_dismissal("done", "nope")
        self.assertFalse(os.path.exists(menubar._dismissed_path()))

    def test_no_advice_is_asked_for_dismissed_sessions(self):
        s = sess("a", state="question")
        s["dismissed"] = {"how": "1h", "label": "Snoozed"}
        self.assertEqual(menubar.due_for_advice([s], {}, {}, NOW), [])


if __name__ == "__main__":
    unittest.main()
