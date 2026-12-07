import io
import json
import os
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401
import hooks

SID = "0f1e2d3c-demo-session"
CMD = "/usr/bin/python3 -I /opt/demo/monitor/hooks.py record"


class EventKind(unittest.TestCase):
    def test_kinds(self):
        n = {"hook_event_name": "Notification"}
        self.assertEqual(hooks.event_kind(n | {"notification_type": "permission_prompt"}), "permission")
        self.assertEqual(hooks.event_kind(n | {"notification_type": "idle_prompt"}), "idle")
        self.assertEqual(hooks.event_kind(n | {"notification_type": "elicitation_dialog"}), "asking")
        self.assertIsNone(hooks.event_kind(n | {"notification_type": "auth_success"}))
        self.assertEqual(hooks.event_kind({"hook_event_name": "Stop"}), "stop")
        self.assertIsNone(hooks.event_kind({"hook_event_name": "PreToolUse"}))

    def test_older_versions_without_type_use_the_message(self):
        n = {"hook_event_name": "Notification"}
        self.assertEqual(hooks.event_kind(n | {"message": "Claude needs your permission to use Bash"}), "permission")
        self.assertEqual(hooks.event_kind(n | {"message": "Claude is waiting for your input"}), "idle")


class Record(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.hooks_dir = os.path.join(self.dir.name, "hooks")

    def tearDown(self):
        self.dir.cleanup()

    def test_keeps_latest_event_per_kind(self):
        perm = {"hook_event_name": "Notification", "notification_type": "permission_prompt", "session_id": SID,
                "message": "Claude needs your permission to use Bash"}
        self.assertTrue(hooks.record(perm, self.hooks_dir, now=100.0))
        self.assertTrue(hooks.record({"hook_event_name": "Stop", "session_id": SID}, self.hooks_dir, now=200.0))
        events = hooks.read_events(SID, self.hooks_dir)
        self.assertEqual(events["permission"]["ts"], 100.0)
        self.assertEqual(events["stop"]["ts"], 200.0)

    def test_ignores_unsafe_ids_and_unused_events(self):
        self.assertFalse(hooks.record({"hook_event_name": "Stop", "session_id": "../escape"}, self.hooks_dir))
        self.assertFalse(hooks.record({"hook_event_name": "PreToolUse", "session_id": SID}, self.hooks_dir))
        self.assertFalse(os.path.exists(self.hooks_dir))

    def test_missing_or_broken_file_reads_empty(self):
        self.assertEqual(hooks.read_events(SID, self.hooks_dir), {})
        os.makedirs(self.hooks_dir)
        with open(os.path.join(self.hooks_dir, f"{SID}.json"), "w") as fh:
            fh.write("{broken")
        self.assertEqual(hooks.read_events(SID, self.hooks_dir), {})
        self.assertEqual(hooks.read_events(None, self.hooks_dir), {})

    def test_record_command_never_fails_or_prints(self):
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("not json")), mock.patch("sys.stdout", out):
            self.assertEqual(hooks.main(["hooks.py", "record"]), 0)
        self.assertEqual(out.getvalue(), "")


class Settings(unittest.TestCase):
    OTHER = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo demo"}]}

    def test_install_keeps_other_settings_and_is_idempotent(self):
        settings = {"model": "sonnet", "hooks": {"PreToolUse": [self.OTHER], "Stop": [self.OTHER]}}
        once = hooks.with_ours(settings, CMD)
        self.assertEqual(once["model"], "sonnet")
        self.assertEqual(once["hooks"]["PreToolUse"], [self.OTHER])
        self.assertEqual(once["hooks"]["Stop"][0], self.OTHER)
        self.assertEqual(once["hooks"]["Notification"][0]["hooks"][0]["command"], CMD)
        self.assertEqual(hooks.with_ours(once, CMD), once)

    def test_uninstall_restores_the_original(self):
        settings = {"model": "sonnet", "hooks": {"Stop": [self.OTHER]}}
        self.assertEqual(hooks.without_ours(hooks.with_ours(settings, CMD)), settings)
        self.assertEqual(hooks.without_ours(hooks.with_ours({}, CMD)), {})

    def test_edit_settings_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "settings.json")
            with open(path, "w") as fh:
                json.dump({"model": "sonnet"}, fh)
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(hooks._edit_settings(lambda s: hooks.with_ours(s, CMD), path), 0)
            with open(path) as fh:
                self.assertIn("Notification", json.load(fh)["hooks"])
            with open(path + ".afcc-backup") as fh:
                self.assertEqual(json.load(fh), {"model": "sonnet"})

    def test_symlinked_settings_stay_a_link_and_keep_mode(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "dotfiles"))
            target = os.path.join(d, "dotfiles", "settings.json")
            link = os.path.join(d, "settings.json")
            with open(target, "w") as fh:
                json.dump({"model": "sonnet"}, fh)
            os.chmod(target, 0o600)
            os.symlink(target, link)
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(hooks._edit_settings(lambda s: hooks.with_ours(s, CMD), link), 0)
            self.assertTrue(os.path.islink(link))
            with open(target) as fh:
                self.assertIn("Notification", json.load(fh)["hooks"])
            self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)
            self.assertTrue(os.path.exists(target + ".afcc-backup"))

    def test_backup_keeps_the_original_across_edits(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "settings.json")
            with open(path, "w") as fh:
                json.dump({"model": "sonnet"}, fh)
            with mock.patch("sys.stdout", io.StringIO()):
                hooks._edit_settings(lambda s: hooks.with_ours(s, CMD), path)
                hooks._edit_settings(hooks.without_ours, path)
            with open(path + ".afcc-backup") as fh:
                self.assertEqual(json.load(fh), {"model": "sonnet"})

    def test_invalid_settings_are_left_alone(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "settings.json")
            with open(path, "w") as fh:
                fh.write("{oops")
            with mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(hooks._edit_settings(lambda s: hooks.with_ours(s, CMD), path), 1)
            with open(path) as fh:
                self.assertEqual(fh.read(), "{oops")


if __name__ == "__main__":
    unittest.main()
