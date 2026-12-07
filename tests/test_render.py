import os
import tempfile
import unittest

import helpers  # noqa: F401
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
        self.assertIn("Bay clear", page)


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
