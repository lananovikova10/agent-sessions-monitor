import json
import os
import re
import shutil
import subprocess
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

    def render_files(self, sessions, advice=None):
        """(page, data.js text, files left in the folder)."""
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "index.html")
            render.render(sessions, advice or {}, out, checked_at=1_800_000_000, next_at=1_800_003_600)
            with open(out) as fh:
                page = fh.read()
            with open(os.path.join(d, render.DATA_JS)) as fh:
                data = fh.read()
            return page, data, sorted(os.listdir(d))

    def test_updates_in_place_instead_of_reloading(self):
        page = self.render([])
        self.assertNotIn('<meta http-equiv="refresh"', page.replace("<noscript><meta http-equiv", ""))
        self.assertIn('<noscript><meta http-equiv="refresh" content="60"></noscript>', page)  # no-JS fallback
        self.assertIn("This page updates in place every minute, except while you are selecting text", page)
        self.assertIn("selectionchange", page)

    def test_data_file_matches_the_page(self):
        page, data, files = self.render_files([strip("a", "question", name="demo-project"), strip("b", "working")])
        self.assertEqual(files, ["data.js", "index.html"])  # no temp files left behind
        prefix, suffix = "window.afccData && afccData(", ");\n"
        self.assertTrue(data.startswith(prefix) and data.endswith(suffix))
        payload = json.loads(data[len(prefix):-len(suffix)])
        self.assertEqual(payload["title"], "(1) Agent Flight Control Center")
        self.assertEqual(set(payload["parts"]), {"atis", "notam", "board", "radar", "needs", "rest"})
        for key, html in payload["parts"].items():
            self.assertIn(f'data-live="{key}" data-v="{payload["v"][key]}">{html}</', page)
        self.assertEqual([b["name"] for b in payload["blips"]], ["demo-project", "b"])
        self.assertIn("demo-project", payload["parts"]["needs"])

    def test_part_versions_change_only_with_their_content(self):
        _, one, _ = self.render_files([strip("a", "working")])
        _, two, _ = self.render_files([strip("a", "working"), strip("b", "ended")])
        v1, v2 = (json.loads(x[x.index("(") + 1:x.rindex(")")])["v"] for x in (one, two))
        self.assertEqual(v1["atis"], v2["atis"])
        self.assertEqual(v1["needs"], v2["needs"])
        self.assertNotEqual(v1["rest"], v2["rest"])

    def test_makes_no_network_requests(self):
        page, data, _ = self.render_files([strip("a", "question"), strip("b", "working")])
        for text in (page, data):
            self.assertIsNone(re.search(r"https?://", text))
            self.assertNotIn("@import", text)
            self.assertNotIn("url(", text)
        self.assertNotIn("<link", page)
        self.assertNotIn("fonts.googleapis", page)

    def test_follows_the_system_theme_with_a_toggle(self):
        page = self.render([])
        self.assertIn('@media (prefers-color-scheme: light) { :root:not([data-theme="dark"]) { color-scheme: light;', page)
        self.assertIn(':root[data-theme="light"] { color-scheme: light;', page)
        self.assertIn('id="theme"', page)
        self.assertIn('localStorage.getItem("afcc-theme")', page)
        self.assertNotIn("#0f1513\"", page)  # the radar takes its colours from the theme

    def test_radar_pauses_when_hidden(self):
        page = self.render([])
        self.assertIn("visibilitychange", page)
        self.assertIn("cancelAnimationFrame(raf)", page)
        self.assertIn("prefers-reduced-motion", page)

    def test_radar_has_a_text_alternative(self):
        page = self.render([strip("w", "working", name="Demo worker"), strip("q", "blocked", name="Fix login bug"),
                            strip("n", "not_found", name="Unreadable demo")])
        self.assertIn('<canvas id="radar" width="560" height="560" aria-hidden="true">', page)
        text = page.split('data-live="radar"', 1)[1].split("</div>", 1)[0]
        self.assertIn("nearest the centre first", text)
        self.assertLess(text.index("Fix login bug: Blocked: needs approval"), text.index("Demo worker: Working"))
        self.assertNotIn("Unreadable demo", text)  # not plotted, so not listed
        self.assertIn("Radar: no sessions.", self.render([]))

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_scripts_parse(self):
        page, data, _ = self.render_files([strip("a", "blocked", last_assistant="Demo\n" * 40, resume_cmd="demo --resume"),
                                           strip("b", "working")], {})
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S) + [data]
        self.assertEqual(len(scripts), 3)
        with tempfile.TemporaryDirectory() as d:
            for i, body in enumerate(scripts):
                path = os.path.join(d, f"s{i}.js")
                with open(path, "w") as fh:
                    fh.write(body)
                res = subprocess.run(["node", "--check", path], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_flap_counters_read_as_numbers(self):
        self.assertEqual(render._flaps(3), '<span class="sr-only">3</span><span class="flap" aria-hidden="true">0</span>'
                                           '<span class="flap" aria-hidden="true">3</span>')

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
