"""Setup off the author's Mac: the Python finder, [schedule], compressed logs on older Python, the first-run
panel and ./afcc doctor (LAN-14)."""
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import helpers
import collect
import doctor
import factcache
import menubar
import render
import schedule
import sources


def read(*parts):
    with open(os.path.join(helpers.ROOT, *parts)) as fh:
        return fh.read()


class Schedule(unittest.TestCase):
    def test_default_without_a_section(self):
        s = schedule.from_config({})
        self.assertEqual(s, schedule.DEFAULT)
        self.assertEqual(list(s.hours), list(range(9, 21)))
        self.assertEqual(schedule.describe(s), "hourly 09:00–20:00, Monday–Friday")

    def test_custom_schedule(self):
        s = schedule.from_config({"schedule": {"days": ["Sat", "sunday"], "first_hour": 10, "last_hour": 12}})
        self.assertEqual(s.weekdays, {5, 6})
        self.assertEqual(list(s.hours), [10, 11, 12])
        self.assertEqual(schedule.describe(s), "hourly 10:00–12:00, Saturday, Sunday")
        self.assertEqual(schedule.describe(schedule.from_config({"schedule": {"days": list(schedule.DAYS),
                                                                              "first_hour": 8, "last_hour": 8}})),
                         "at 08:00, every day")

    def test_wrong_values_say_what_is_wrong(self):
        for sec, word in [({"days": ["mon", "funday"]}, "funday"), ({"days": []}, "days"),
                          ({"first_hour": 24}, "first_hour"), ({"last_hour": True}, "last_hour"),
                          ({"first_hour": 18, "last_hour": 9}, "after"), ({"hours": 3}, "unknown keys")]:
            with self.subTest(sec=sec), self.assertRaises(ValueError) as cm:
                schedule.from_config({"schedule": sec})
            self.assertIn(word, str(cm.exception))

    def test_load_falls_back_with_a_notice(self):
        s, problem = schedule.load({"schedule": {"first_hour": 30}})
        self.assertEqual(s, schedule.DEFAULT)
        self.assertIn("first_hour", problem)
        self.assertEqual(schedule.load({}), (schedule.DEFAULT, None))

    def test_launchd_counts_weekdays_from_sunday(self):
        entries = schedule.launchd_entries(schedule.from_config({"schedule": {"days": ["mon", "sun"],
                                                                              "first_hour": 9, "last_hour": 10}}))
        self.assertEqual(entries, [{"Weekday": 1, "Hour": 9, "Minute": 0}, {"Weekday": 1, "Hour": 10, "Minute": 0},
                                   {"Weekday": 7, "Hour": 9, "Minute": 0}, {"Weekday": 7, "Hour": 10, "Minute": 0}])

    def test_launchd_xml_parses_as_the_plist_install_sh_writes(self):
        xml = schedule.launchd_xml(schedule.DEFAULT)
        doc = ('<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict><key>StartCalendarInterval</key>'
               f'<array>{xml}</array></dict></plist>').encode()
        self.assertEqual(plistlib.loads(doc)["StartCalendarInterval"], schedule.launchd_entries(schedule.DEFAULT))
        self.assertEqual(len(xml.splitlines()), 60)  # 12 hours x 5 days, as before

    def test_command_line(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sessions.toml")
            with open(path, "w") as fh:
                fh.write('[schedule]\ndays = ["tue"]\nfirst_hour = 7\nlast_hour = 7\n')
            with mock.patch("sys.stdout") as out:
                self.assertEqual(schedule.main([path]), 0)
            self.assertIn("at 07:00, Tuesday", "".join(c.args[0] for c in out.write.call_args_list))
            with open(path, "w") as fh:
                fh.write('[schedule]\nfirst_hour = 99\n')
            with mock.patch("sys.stderr"):
                self.assertEqual(schedule.main(["--launchd", path]), 1)

    def test_installer_and_sweep_read_the_same_schedule(self):
        install = read("install.sh")
        self.assertIn("monitor/schedule.py --launchd", install)
        self.assertNotIn("for h in", install)
        self.assertFalse(hasattr(__import__("run"), "HOURS"))


class FindPython(unittest.TestCase):
    def test_no_fixed_python_path(self):
        for parts in (("run.sh",), ("afcc",), ("install.sh",), ("menubar", "afcc.1m.sh")):
            body = read(*parts)
            with self.subTest(script=parts[-1]):
                self.assertIn("find_python.sh", body)
                self.assertNotIn("/opt/homebrew/bin/python3 -I", body)

    def test_entry_points_are_executable(self):
        # git keeps the mode from the checkout: a 644 afcc breaks `./afcc doctor` on every fresh clone
        for name in ("afcc", "run.sh", "install.sh", "install-menubar.sh"):
            with self.subTest(script=name):
                self.assertTrue(os.access(os.path.join(helpers.ROOT, name), os.X_OK), f"{name} isn't executable")
                mode = subprocess.run(["git", "ls-files", "-s", name], cwd=helpers.ROOT, capture_output=True,
                                      text=True).stdout.split(" ")[0] if shutil.which("git") else ""
                if mode:  # in a git checkout: the committed mode too
                    self.assertEqual(mode, "100755", f"{name} is committed without the executable bit")

    @unittest.skipUnless(shutil.which("zsh"), "needs zsh")
    def test_scripts_parse(self):
        scripts = [os.path.join(helpers.ROOT, *p) for p in (("afcc",), ("run.sh",), ("install.sh",),
                                                            ("menubar", "afcc.1m.sh"), ("monitor", "find_python.sh"))]
        proc = subprocess.run(["zsh", "-n", *scripts], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def fake(self, d, name, version):
        path = os.path.join(d, name)
        with open(path, "w") as fh:
            fh.write(f"#!/bin/sh\necho {version}\n")
        os.chmod(path, 0o755)
        return path

    def find(self, d, **env):
        script = os.path.join(helpers.ROOT, "monitor", "find_python.sh")
        # with the scripts' strict mode, so a candidate that fails can't end the search early
        return subprocess.run(["zsh", "-c", f"set -euo pipefail; source {script}; afcc_python"], capture_output=True, text=True,
                              env={"PATH": f"{d}:/bin", "HOME": d, **env}, timeout=60)

    @unittest.skipUnless(shutil.which("zsh"), "needs zsh")
    def test_picks_the_newest_python_on_the_path(self):
        with tempfile.TemporaryDirectory() as d:
            self.fake(d, "python3", "310")
            self.fake(d, "python3.13", "not-a-version; exit 1")  # a broken one is skipped
            newest = self.fake(d, "python3.14", "399")  # newer than any real Python here
            self.assertEqual(self.find(d).stdout.strip(), newest)

    @unittest.skipUnless(shutil.which("zsh"), "needs zsh")
    def test_afcc_python_wins_when_new_enough(self):
        with tempfile.TemporaryDirectory() as d:
            self.fake(d, "python3.14", "399")
            chosen = self.fake(d, "mine", "312")
            self.assertEqual(self.find(d, AFCC_PYTHON=chosen).stdout.strip(), chosen)
            too_old = self.fake(d, "old", "309")
            self.assertNotEqual(self.find(d, AFCC_PYTHON=too_old).stdout.strip(), too_old)


class CompressedLogs(unittest.TestCase):
    def no_zstd(self):
        return mock.patch.dict(sys.modules, {"compression": None, "compression.zstd": None})

    def test_open_zstd_says_what_to_do(self):
        with self.no_zstd(), self.assertRaises(factcache.ZstdUnavailable) as cm:
            factcache.open_zstd("/x/rollout.jsonl.zst")
        self.assertIn("3.14", str(cm.exception))
        self.assertIn("./afcc doctor", str(cm.exception))
        with self.no_zstd():
            self.assertFalse(factcache.zstd_available())

    def test_session_says_why_it_cant_be_read(self):
        tid = "0000-demo"
        with tempfile.TemporaryDirectory() as d:
            day = os.path.join(d, "sessions", "2026", "01", "02")
            os.makedirs(day)
            with open(os.path.join(d, "session_index.jsonl"), "w") as fh:
                fh.write(json.dumps({"id": tid, "thread_name": "Fix login bug"}) + "\n")
            with open(os.path.join(day, f"rollout-2026-01-02-{tid}.jsonl.zst"), "wb") as fh:
                fh.write(b"\x28\xb5\x2f\xfd")
            with self.no_zstd(), mock.patch.object(collect, "CODEX_DIR", d), \
                    mock.patch.object(collect, "_claude_registry", lambda: []):
                out = collect.collect([{"kind": "codex", "id": tid, "name": "Fix login bug"}])
        self.assertEqual(out[0]["state"], "not_found")
        self.assertIn("compressed", out[0]["reason"])
        self.assertIn("1 Codex session can't be read", collect.unreadable_notice(out))
        self.assertIsNone(collect.unreadable_notice([{"state": "not_found"}]))


class SourceReport(unittest.TestCase):
    def test_statuses(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "claude"))
            patches = [mock.patch.object(sources, "CLAUDE_DIR", os.path.join(d, "claude")),
                       mock.patch.object(sources, "CODEX_DIR", os.path.join(d, "codex")),
                       mock.patch.object(sources, "JUNIE_DIR", os.path.join(d, "junie")),
                       mock.patch.object(sources, "aircli_path", lambda: "/x/aircli")]
            for p in patches:
                p.start()
            try:
                cfg = {"discover": {"sources": ["claude", "codex", "air", "junie"], "active_days": 3}}
                sessions = [{"kind": "claude", "state": "working"}, {"kind": "claude", "state": "not_found"}]
                report = {r["source"]: r for r in sources.source_report(
                    cfg, sessions, ["Air cloud tasks are off the scope: the Air CLI sign-in expired. Run `aircli login`."])}
            finally:
                for p in patches:
                    p.stop()
        self.assertEqual(report["claude"]["status"], "ok")
        self.assertEqual(report["claude"]["detail"], "2 sessions running or active in the last 3 days, 1 can't be read")
        self.assertEqual(report["codex"]["status"], "missing")
        self.assertEqual(report["air"]["status"], "error")
        self.assertIn("aircli login", report["air"]["detail"])
        self.assertEqual(report["gemini"]["status"], "off")
        self.assertEqual(list(report), list(sources.ALL_SOURCES))


class AirReplies(unittest.TestCase):
    def air(self, reply):
        proc = subprocess.CompletedProcess([], 0, stdout=json.dumps(reply), stderr="")
        with mock.patch.object(sources, "aircli_path", lambda: "/x/aircli"), \
                mock.patch.object(sources.subprocess, "run", lambda *a, **k: proc):
            return sources.discover_air(86400)

    def test_unknown_shape_is_named(self):
        entries, note = self.air({"page": 1, "rows": [{"id": "t1"}]})
        self.assertEqual(entries, [])
        self.assertIn("fields: page, rows", note)

    def test_tasks_without_ids_are_named(self):
        entries, note = self.air([{"uuid": "t1", "status": "running"}])
        self.assertEqual(entries, [])
        self.assertIn("1 tasks without an id (fields: status, uuid)", note)

    def test_known_shape_still_reads(self):
        entries, note = self.air({"tasks": [{"id": "t1", "status": "running", "title": "Fix login bug"}]})
        self.assertIsNone(note)
        self.assertEqual([e["name"] for e in entries], ["Fix login bug"])
        self.assertEqual(self.air([]), ([], None))


REPORT = [{"source": "claude", "label": "Claude Code", "status": "ok", "count": 2, "unreadable": 0,
           "detail": "2 sessions running or active in the last 3 days"},
          {"source": "air", "label": "Air cloud", "status": "error", "count": 0, "unreadable": 0,
           "detail": "Air CLI sign-in expired. Run `aircli login`."}]


class FirstRunPage(unittest.TestCase):
    def render(self, **kw):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "index.html")
            render.render([], {}, out, checked_at=1_800_000_000, **kw)
            with open(out) as fh:
                return fh.read()

    def test_panel_lists_each_source(self):
        page = self.render(first_run=REPORT)
        self.assertIn("First sweep · what each source found", page)
        self.assertIn('<li class="f-error">', page)
        self.assertIn("<code>aircli login</code>", page)
        self.assertIn("./afcc doctor", page)

    def test_no_panel_after_the_first_sweep(self):
        self.assertNotIn("First sweep ·", self.render())

    def test_footer_follows_the_schedule(self):
        self.assertIn("advice\n    comes from the sweeps (at 07:00, Tuesday)", self.render(schedule_text="at 07:00, Tuesday"))
        self.assertIn("(hourly 09:00–20:00, Monday–Friday)", self.render())

    def test_menu_bar_tick_keeps_the_panel_and_the_schedule(self):
        with tempfile.TemporaryDirectory() as d:
            page = os.path.join(d, "index.html")
            cfg = {"schedule": {"days": ["sat"], "first_hour": 6, "last_hour": 6}}
            with mock.patch.object(menubar, "DASHBOARD", page), mock.patch.object(menubar, "_config", lambda: cfg):
                menubar.write_page([], {}, {"checked_at": time.time(), "first_run": REPORT}, time.time())
            with open(page) as fh:
                html = fh.read()
        self.assertIn("First sweep · what each source found", html)
        self.assertIn("(at 06:00, Saturday)", html)
        self.assertIn("Next sweep <b>Sat 06:00</b>", html)


class DoctorPython(unittest.TestCase):
    def test_too_old(self):
        (c,) = doctor.check_python((3, 10), "/x/python3", zstd=False)
        self.assertEqual(c.status, doctor.FIX)
        self.assertIn("3.11", c.title)

    def test_fine(self):
        checks = doctor.check_python((3, 14), "/x/python3", zstd=True)
        self.assertEqual([c.status for c in checks], [doctor.OK, doctor.OK])
        self.assertEqual([c.status for c in doctor.check_python((3, 12), "/x", zstd=False)], [doctor.OK])

    def test_unreadable_sessions_need_3_14(self):
        sessions = [{"kind": "codex", "state": "not_found", "unreadable": "zstd"}, {"kind": "codex", "state": "working"}]
        (c,) = doctor.check_compressed(sessions, zstd=False, version=(3, 12), compressed=4)
        self.assertEqual(c.status, doctor.FIX)
        self.assertIn("1 Codex session shows as \"Can't read\"", c.title)
        self.assertIn("uv python install 3.14", c.fix)

    def test_old_compressed_logs_outside_the_window_are_no_fix(self):
        # one old archived .zst, and nothing in the window: the sources table says 0 can't be read, so no FIX
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "archived_sessions"))
            open(os.path.join(d, "archived_sessions", "rollout-2025-01-02-0000-demo.jsonl.zst"), "wb").close()
            with mock.patch.object(sources, "CODEX_DIR", d):
                (c,) = doctor.check_compressed([], zstd=False, version=(3, 12))
        self.assertEqual(c.status, doctor.SKIP)
        self.assertIn("1 older compressed Codex log", c.title)
        self.assertEqual(doctor.check_compressed([], zstd=False, compressed=0)[0].status, doctor.SKIP)
        self.assertEqual(doctor.check_compressed([{"unreadable": "zstd"}], zstd=True), [])


class DoctorConfig(unittest.TestCase):
    def check(self, text):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sessions.toml")
            with open(path, "w") as fh:
                fh.write(text)
            return doctor.check_config(path)

    def test_good_and_bad(self):
        cfg, checks = self.check("[discover]\nactive_days = 3\n")
        self.assertEqual(cfg["discover"]["active_days"], 3)
        self.assertEqual(checks[1].title, "Schedule: hourly 09:00–20:00, Monday–Friday")
        cfg, checks = self.check("[schedule]\nfirst_hour = 25\n")
        self.assertEqual(checks[1].status, doctor.FIX)
        self.assertIn("./install.sh", checks[1].fix)
        cfg, checks = self.check("[discover\n")
        self.assertIsNone(cfg)
        self.assertEqual(checks[0].status, doctor.FIX)

    def test_repository_config_is_valid(self):
        cfg, checks = doctor.check_config(os.path.join(helpers.ROOT, "sessions.toml"))
        self.assertEqual({c.status for c in checks}, {doctor.OK})


class DoctorLaunchd(unittest.TestCase):
    def check(self, job, cfg=None, root="/demo/afcc"):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "job.plist")
            if job is not None:
                with open(path, "wb") as fh:
                    plistlib.dump(job, fh)
            return doctor.check_launchd(cfg or {}, root, path)

    def job(self, entries=None, root="/demo/afcc"):
        return {"ProgramArguments": ["/bin/zsh", f"{root}/run.sh"],
                "StartCalendarInterval": entries or schedule.launchd_entries(schedule.DEFAULT)}

    def test_states(self):
        self.assertEqual(self.check(None)[0].fix, "Run ./install.sh.")
        self.assertEqual(self.check(self.job())[0].status, doctor.OK)
        self.assertIn("another copy", self.check(self.job(root="/elsewhere"))[0].title)
        stale = self.check(self.job(), {"schedule": {"days": ["sat"]}})[0]
        self.assertEqual(stale.status, doctor.WARN)
        self.assertIn("[schedule]", stale.title)

    def test_label_matches_install_sh(self):
        self.assertEqual(doctor.launchd_label("Demo.User"), "com.demo-user.agent-sessions-monitor")
        self.assertIn("agent-sessions-monitor", read("install.sh"))


class DoctorMenubar(unittest.TestCase):
    def test_states(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(doctor.check_menubar(d)[0].status, doctor.SKIP)
            with open(os.path.join(d, "afcc.1m.sh"), "w") as fh:
                fh.write("exec /opt/homebrew/bin/python3 -I x\n")
            self.assertEqual(doctor.check_menubar(d)[0].status, doctor.FIX)
            with open(os.path.join(d, "afcc.1m.sh"), "w") as fh:
                fh.write(read("menubar", "afcc.1m.sh"))
            self.assertEqual(doctor.check_menubar(d)[0].status, doctor.OK)


class DoctorClaude(unittest.TestCase):
    def check(self, code=0, out="", err="", which="/x/claude"):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, code, stdout=out, stderr=err)
        checks = doctor.check_claude(lambda name: which, run)
        if which:
            self.assertEqual(calls, [["/x/claude", "auth", "status"]])  # never a model call
        return checks[0]

    def test_missing(self):
        c = self.check(which=None)
        self.assertEqual(c.status, doctor.FIX)
        self.assertIn("--no-ai", c.fix)

    def test_signed_in_and_out(self):
        self.assertEqual(self.check(0, json.dumps({"loggedIn": True})).status, doctor.OK)
        self.assertEqual(self.check(0, "Logged in").status, doctor.OK)
        out = self.check(1, json.dumps({"loggedIn": False}))
        self.assertEqual(out.status, doctor.FIX)
        self.assertIn("claude auth login", out.fix)
        self.assertEqual(self.check(1, "", "Not logged in").status, doctor.FIX)

    def test_older_cli(self):
        c = self.check(1, "", "error: unknown command 'auth'")
        self.assertEqual(c.status, doctor.WARN)
        self.assertIn("claude update", c.fix)


class DoctorSources(unittest.TestCase):
    def test_air_sign_in_and_empty_sources(self):
        cfg = {"discover": {"sources": ["air"], "active_days": 3}}
        note = "Air cloud tasks are off the scope: the Air CLI sign-in expired. Run `aircli login` to bring them back."
        with mock.patch.object(sources, "discover", lambda c: ([], [note])), \
                mock.patch.object(doctor, "check_compressed", lambda sessions: []), \
                mock.patch.object(sources, "aircli_path", lambda: "/x/aircli"):
            checks, report = doctor.check_sources(cfg)
        self.assertEqual(checks[0].status, doctor.FIX)
        self.assertEqual(checks[0].fix, "Run `aircli login`.")
        self.assertEqual(checks[1].status, doctor.WARN)
        self.assertEqual(len(report), len(sources.ALL_SOURCES))


class DoctorMain(unittest.TestCase):
    def test_prints_fixes_and_exits_1(self):
        fix = [doctor.Check(doctor.FIX, "`claude` isn't signed in", "Run `claude auth login`.")]
        with mock.patch.object(doctor, "check_python", lambda: [doctor.Check(doctor.OK, "Python 3.14 at /x")]), \
                mock.patch.object(doctor, "check_launchd", lambda cfg: []), \
                mock.patch.object(doctor, "check_menubar", lambda: []), \
                mock.patch.object(doctor, "check_claude", lambda: fix), \
                mock.patch.object(doctor, "check_sources", lambda cfg: ([], REPORT)), \
                mock.patch("sys.stdout") as out:
            code = doctor.main(["--config", os.path.join(helpers.ROOT, "sessions.toml")])
        text = "".join(c.args[0] for c in out.write.call_args_list)
        self.assertEqual(code, 1)
        self.assertIn("  FIX   `claude` isn't signed in\n        -> Run `claude auth login`.", text)
        self.assertIn("Claude Code    2 sessions running or active in the last 3 days", text)
        self.assertIn("1 thing to fix", text)


if __name__ == "__main__":
    unittest.main()
