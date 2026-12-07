import unittest

import helpers  # noqa: F401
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
