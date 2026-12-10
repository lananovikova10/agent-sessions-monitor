import os
import tempfile
import time
import unittest

import helpers  # noqa: F401
import collect
import render


def strip(key, state, **kw):
    s = {"key": key, "kind": "claude", "state": state, "name": key, "app": "CLI", "cwd": "/tmp/demo",
         "reason": "Turn finished.", "fingerprint": "f" + key, "last_activity_ts": 1_800_000_000}
    s.update(kw)
    return s


class Render(unittest.TestCase):
    def render(self, sessions, advice=None):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "index.html")
            render.render(sessions, advice or {}, out, checked_at=1_800_000_000, next_at=1_800_003_600)
            with open(out) as fh:
                return fh.read()

    def test_title_counts_sessions_that_need_you(self):
        page = self.render([strip("a", "question"), strip("b", "working")])
        self.assertIn("<title>(1) Agent Flight Control Center</title>", page)

    def test_no_count_when_nothing_waits(self):
        page = self.render([strip("b", "working")])
        self.assertIn("<title>Agent Flight Control Center</title>", page)

    def test_names_are_escaped(self):
        page = self.render([strip("x", "question", name="<script>alert(1)</script>")])
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_empty_bay(self):
        page = self.render([])
        self.assertIn("All clear. Nothing is waiting on you.", page)
        self.assertIn("No other sessions.", page)

    def test_reloads_every_minute(self):
        page = self.render([])
        self.assertIn('<meta http-equiv="refresh" content="60">', page)
        self.assertIn("This page reloads every minute.", page)

    def test_advice_older_than_latest_activity_is_marked(self):
        advice = {"a": {"fingerprint": "old", "needs_you": True, "urgency": "now", "headline": "Answer the demo question",
                        "needed_from_you": "Pick a database", "next_steps": ["Reply \"use SQLite\""]}}
        page = self.render([strip("a", "working", reason="Agent is working.")], advice)
        self.assertIn("advice is from before the latest activity", page)
        self.assertIn("Agent is working.", page)          # the live state leads
        self.assertNotIn("Answer the demo question", page)
        self.assertNotIn("Pick a database", page)
        self.assertIn("use SQLite", page)                 # old steps stay, marked
        self.assertIn('prio p-later', page)               # not "now" any more
        self.assertIn("<title>Agent Flight Control Center</title>", page)

    def test_matching_advice_is_shown_unmarked(self):
        advice = {"a": {"fingerprint": "fa", "needs_you": True, "urgency": "now", "headline": "Answer the demo question",
                        "needed_from_you": "Pick a database", "next_steps": []}}
        page = self.render([strip("a", "question")], advice)
        self.assertIn("Answer the demo question", page)
        self.assertIn("Pick a database", page)
        self.assertNotIn("advice is from before", page)

    def footer(self, cost):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "index.html")
            render.render([], {}, out, checked_at=1_800_000_000, advice_cost=cost)
            with open(out) as fh:
                return fh.read()

    def test_footer_shows_the_last_sweeps_cost(self):
        self.assertIn("Last sweep: advice cost $0.042 in 3 model calls.", self.footer({"usd": 0.0421, "calls": 3}))

    def test_footer_says_when_the_ai_step_was_skipped(self):
        self.assertIn("Last sweep: AI step skipped (--no-ai), no advice cost.", self.footer({"skipped": True}))

    def test_footer_says_when_no_cost_was_recorded(self):
        self.assertIn("Last sweep: advice cost not recorded yet.", self.footer(None))

    def test_cost_text(self):
        self.assertEqual(render.cost_text(None), "")
        self.assertEqual(render.cost_text({"usd": 0, "calls": 0}), "advice cost $0: all advice was cached")
        self.assertEqual(render.cost_text({"usd": 1.234, "calls": 1}), "advice cost $1.23 in 1 model call")

    def test_stale_advice_carries_its_error(self):
        advice = {"a": {"fingerprint": "fa", "headline": "Old demo advice", "stale": True, "error": "timed out"}}
        page = self.render([strip("a", "question")], advice)
        self.assertIn('<span class="stale" title="timed out">advice not refreshed this sweep</span>', page)

    def test_plain_labels_by_default(self):
        page = self.render([strip("a", "blocked"), strip("b", "ended"), strip("c", "not_found"), strip("d", "dormant")])
        for label in ("Blocked: needs approval", "Can&#x27;t read", "Idle 2+ days", "Ended"):
            self.assertIn(label, page)
        for jargon in ("Holding", "Off frequency", "No transponder", "NOTAM", "Information <b>", "SQ ",
                       "Controller (you)", "Pilot (agent)", "clearance", "Flight log", "Other traffic"):
            self.assertNotIn(jargon, page)

    def test_aviation_theme_is_optional(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "index.html")
            render.render([strip("a", "blocked")], {}, out, notices=["Demo notice"], theme_name="aviation")
            with open(out) as fh:
                page = fh.read()
        self.assertIn("Holding · needs your clearance", page)
        self.assertIn("<b>NOTAM</b>", page)
        self.assertIn("Pilot (agent)", page)
        self.assertNotIn("SQ ", page)  # squawk codes are gone in every theme

    def test_unknown_theme_falls_back_to_plain(self):
        self.assertEqual(render.state_label("blocked", "nope"), "Blocked: needs approval")
        self.assertEqual(render.state_label("blocked", ["not", "a", "name"]), "Blocked: needs approval")
        self.assertEqual(render.state_label("blocked", "aviation", short=True), "Holding")

    def test_legend_explains_every_state(self):
        page = self.render([strip("a", "working")])
        legend = page.split('<div class="legend">', 1)[1].split("</dl>", 1)[0]
        self.assertIn("What the states mean", legend)
        for state, (label, _, meaning) in render.STATE_LABEL.items():
            self.assertIn(f'<div class="s-{state}">', legend)
            self.assertIn(meaning.replace("'", "&#x27;"), legend)

    def test_themes_cover_the_same_states_and_words(self):
        self.assertEqual(set(render.STATE_LABEL), set(collect.STATE_ORDER))
        self.assertEqual(set(render.STATE_LABEL), set(render.AVIATION_LABEL))
        self.assertEqual(set(render.WORDS["plain"]), set(render.WORDS["aviation"]))

    def test_header_shows_live_time_and_sweep(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "index.html")
            render.render([], {}, out, checked_at=None, live_at=1_800_000_000)
            with open(out) as fh:
                page = fh.read()
        live = time.strftime("%H:%M", time.localtime(1_800_000_000))
        self.assertIn(f"States <b>{live}</b>", page)
        self.assertIn("Advice sweep <b>never</b>", page)


class Urgency(unittest.TestCase):
    def test_rules_when_advice_is_outdated(self):
        self.assertEqual(render.urgency(strip("a", "question"), {"fingerprint": "old", "urgency": "later"}), "now")
        self.assertEqual(render.urgency(strip("a", "your_turn"), {}), "soon")
        self.assertEqual(render.urgency(strip("a", "working"), {"fingerprint": "old", "urgency": "now"}), "later")
        self.assertEqual(render.urgency(strip("a", "working"), {"fingerprint": "fa", "urgency": "now"}), "now")


class NeedsYou(unittest.TestCase):
    def test_rules_when_no_fresh_advice(self):
        self.assertTrue(render.needs_you(strip("a", "blocked"), {}))
        self.assertFalse(render.needs_you(strip("a", "working"), {}))
        self.assertFalse(render.needs_you(strip("a", "ended"), {"needs_you": True, "fingerprint": "fa"}))

    def test_fresh_advice_wins(self):
        s = strip("a", "your_turn")
        self.assertFalse(render.needs_you(s, {"needs_you": False, "fingerprint": "fa"}))
        self.assertTrue(render.needs_you(s, {"needs_you": False, "fingerprint": "stale"}))


class NextCheck(unittest.TestCase):
    def test_lands_on_schedule(self):
        import time
        nxt = render.next_check(time.time(), range(9, 21), {0, 1, 2, 3, 4})
        lt = time.localtime(nxt)
        self.assertIn(lt.tm_hour, range(9, 21))
        self.assertIn(lt.tm_wday, {0, 1, 2, 3, 4})


if __name__ == "__main__":
    unittest.main()
