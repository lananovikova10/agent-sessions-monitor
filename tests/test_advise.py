import json
import os
import threading
import unittest
from unittest import mock

import helpers  # noqa: F401
import advise

NOW = 1_800_000_000.0
# Made-up secrets, assembled at run time so no token-shaped string sits in the repository.
FAKE_KEYS = ["sk-" + "ant-" + "a1" * 12, "gh" + "p_" + "B2" * 18, "AK" + "IA" + "C3D4" * 4, "xo" + "xb-" + "1234-abcd" * 2,
             "ey" + "JhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl"]


def session(key, cwd="/Users/demo/code/demo-project", state="your_turn", **kw):
    s = {"key": key, "kind": "claude", "name": key, "cwd": cwd, "state": state, "reason": "Turn finished.",
         "fingerprint": "f" + key, "last_user": "Fix login bug", "last_assistant": "Done. Want me to open a PR?",
         "last_activity_ts": NOW - 600}
    s.update(kw)
    return s


def reply_for(payload):
    """A model reply giving advice to every session in the payload."""
    keys = [s["key"] for s in json.loads(payload)["sessions"]]
    return json.dumps({k: {"needs_you": True, "headline": f"Advice for {k}", "next_steps": ["Reply \"yes\""],
                           "urgency": "soon"} for k in keys}), 0.01


class Redact(unittest.TestCase):
    def test_known_key_shapes_are_removed(self):
        for key in FAKE_KEYS:
            out = advise.redact(f"use {key} here")
            self.assertNotIn(key, out)
            self.assertIn("[redacted]", out)

    def test_labelled_values_keep_their_label(self):
        self.assertEqual(advise.redact("API_KEY=demo-value-123456"), "API_KEY=[redacted]")
        self.assertEqual(advise.redact('"password": "hunter2-demo"'), '"password": "[redacted]"')
        self.assertEqual(advise.redact("Authorization: Bearer abc.def-ghi_jkl"), "Authorization: Bearer [redacted]")
        self.assertEqual(advise.redact("https://demo:s3cret-pass@example.com/repo"),
                         "https://demo:[redacted]@example.com/repo")

    def test_private_key_blocks_even_when_cut_off(self):
        text = "key:\n-----BEGIN RSA PRIVATE KEY-----\nMIIEdemo\nmore"
        self.assertEqual(advise.redact(text), "key:\n[redacted]")

    def test_ordinary_text_is_kept(self):
        text = "Fix login bug: the token expired after 1200 tokens; see PR #45 at https://example.com/pull/45"
        self.assertEqual(advise.redact(text), text)

    def test_nested_values(self):
        out = advise.redact({"pending": [{"summary": f"curl -H 'x: {FAKE_KEYS[0]}'"}], "n": 3})
        self.assertNotIn(FAKE_KEYS[0], json.dumps(out))
        self.assertEqual(out["n"], 3)


class Exclude(unittest.TestCase):
    def test_patterns(self):
        s = session("a", cwd="/Users/demo/clients/acme/app")
        self.assertTrue(advise.excluded(s, ["/Users/demo/clients"]))       # a folder covers what's inside
        self.assertTrue(advise.excluded(s, ["/Users/demo/clients/*"]))
        self.assertTrue(advise.excluded(s, ["*/acme*"]))
        self.assertFalse(advise.excluded(s, ["/Users/demo/client"]))       # not a prefix of a name
        self.assertFalse(advise.excluded(s, []))
        self.assertFalse(advise.excluded(session("b", cwd=None), ["*"]))

    def test_case_is_ignored(self):
        s = session("a", cwd="/Users/demo/clients/acme")
        self.assertTrue(advise.excluded(s, ["/Users/demo/Clients"]))

    def test_bad_setting_is_ignored(self):
        self.assertEqual(advise.options({"ai_exclude_cwd": 3})["exclude_cwd"], [])
        self.assertEqual(advise.options({"ai_exclude_cwd": ["~/clients", 3]})["exclude_cwd"], ["~/clients"])

    def test_home_is_expanded(self):
        s = session("a", cwd=os.path.expanduser("~/clients/acme"))
        self.assertTrue(advise.excluded(s, ["~/clients"]))

    def test_options_from_settings(self):
        self.assertEqual(advise.options({}), {"model": "sonnet", "timeout": 300, "exclude_cwd": []})
        self.assertEqual(advise.options({"ai_exclude_cwd": "~/clients", "advice_timeout_s": "60"})["exclude_cwd"],
                         ["~/clients"])


class Advise(unittest.TestCase):
    def test_excluded_project_sends_nothing(self):
        sessions = [session("a", cwd="/Users/demo/clients/acme", last_user="secret client plan")]
        with mock.patch.object(advise, "_run_claude") as run:
            result, error, cost = advise.advise(sessions, {}, exclude_cwd=["/Users/demo/clients"])
        run.assert_not_called()
        self.assertIsNone(error)
        self.assertEqual(cost, {"usd": 0.0, "calls": 0})
        self.assertTrue(result["a"]["excluded"])
        self.assertEqual(result["a"]["fingerprint"], "fa")
        self.assertNotIn("needs_you", result["a"])  # the state rules decide

    def test_excluded_sessions_are_left_out_of_a_shared_call(self):
        payloads = []

        def run(payload, model, timeout):
            payloads.append(payload)
            return reply_for(payload)
        sessions = [session("a"), session("hidden", cwd="/Users/demo/clients/acme", last_user="secret client plan")]
        # Old advice from before the folder was excluded is not reused.
        cache = {"hidden": {"fingerprint": "fhidden", "headline": "Old advice"}}
        with mock.patch.object(advise, "_run_claude", run):
            result, error, _ = advise.advise(sessions, cache, exclude_cwd=["/Users/demo/clients"])
        self.assertEqual(len(payloads), 1)
        self.assertNotIn("acme", payloads[0])
        self.assertNotIn("secret client plan", payloads[0])
        self.assertEqual(result["a"]["headline"], "Advice for a")
        self.assertTrue(result["hidden"]["excluded"])

    def test_secrets_are_redacted_before_sending(self):
        payloads = []

        def run(payload, model, timeout):
            payloads.append(payload)
            return reply_for(payload)
        sessions = [session("a", last_user=f"deploy with {FAKE_KEYS[0]}", recent_errors=[f"bad key {FAKE_KEYS[1]}"],
                            pending=[{"tool": "Bash", "summary": "export TOKEN=demo-token-value", "since": NOW}])]
        with mock.patch.object(advise, "_run_claude", run):
            advise.advise(sessions, {})
        for key in FAKE_KEYS[:2] + ["demo-token-value"]:
            self.assertNotIn(key, payloads[0])
        self.assertIn("deploy with [redacted]", payloads[0])
        self.assertNotIn("since", payloads[0])
        self.assertIn("since", sessions[0]["pending"][0])  # the session's own facts are untouched

    def test_sessions_go_out_in_chunks_of_five(self):
        sizes, lock = [], threading.Lock()

        def run(payload, model, timeout):
            with lock:
                sizes.append(len(json.loads(payload)["sessions"]))
            return reply_for(payload)
        sessions = [session(f"s{i}") for i in range(12)]
        with mock.patch.object(advise, "_run_claude", run):
            result, error, cost = advise.advise(sessions, {})
        self.assertEqual(sorted(sizes), [2, 5, 5])
        self.assertIsNone(error)
        self.assertEqual(len(result), 12)
        self.assertEqual(cost["calls"], 3)
        self.assertAlmostEqual(cost["usd"], 0.03)

    def test_one_failed_chunk_leaves_the_others_fresh(self):
        calls = {}

        def run(payload, model, timeout):
            keys = [s["key"] for s in json.loads(payload)["sessions"]]
            calls[keys[0]] = calls.get(keys[0], 0) + 1
            if "s5" in keys:
                raise RuntimeError("claude -p exited 1: overloaded")
            return reply_for(payload)
        sessions = [session(f"s{i}") for i in range(10)]
        cache = {"s5": {"fingerprint": "old", "headline": "Old advice", "generated_at": NOW - 3600}}
        with mock.patch.object(advise, "_run_claude", run):
            result, error, cost = advise.advise(sessions, cache)
        self.assertEqual(calls, {"s0": 1, "s5": 2})  # the failed chunk was retried once
        for i in range(5):
            self.assertEqual(result[f"s{i}"]["headline"], f"Advice for s{i}")
            self.assertNotIn("stale", result[f"s{i}"])
        self.assertTrue(result["s5"]["stale"])
        self.assertEqual(result["s5"]["error"], "claude -p exited 1: overloaded")
        self.assertNotIn("s6", result)  # no advice yet, and none invented
        self.assertIn("advice failed for 5 of 10 sessions", error)
        self.assertIn("s5", error)
        self.assertEqual(cost["calls"], 3)

    def test_a_timeout_is_not_retried(self):
        attempts = []

        def run(payload, model, timeout):
            attempts.append(1)
            raise advise.AdviceTimeout(f"claude -p timed out after {timeout} s")
        cache = {"a": {"fingerprint": "old", "headline": "Old"}}
        with mock.patch.object(advise, "_run_claude", run):
            result, error, cost = advise.advise([session("a")], cache, timeout=60)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(cost["calls"], 1)
        self.assertEqual(result["a"]["error"], "claude -p timed out after 60 s")
        self.assertIn("claude -p timed out after 60 s", error)

    def test_a_retry_can_succeed(self):
        attempts = []

        def run(payload, model, timeout):
            attempts.append(1)
            if len(attempts) == 1:
                return "Sorry, no JSON here", 0.02
            return reply_for(payload)
        with mock.patch.object(advise, "_run_claude", run):
            result, error, cost = advise.advise([session("a")], {})
        self.assertIsNone(error)
        self.assertEqual(result["a"]["headline"], "Advice for a")
        self.assertEqual(cost["calls"], 2)
        self.assertAlmostEqual(cost["usd"], 0.03)  # the bad reply was paid for too

    def test_missing_session_in_reply_is_reported(self):
        with mock.patch.object(advise, "_run_claude", lambda p, m, t: ("{}", 0.01)):
            result, error, _ = advise.advise([session("a")], {"a": {"fingerprint": "old", "headline": "Old"}})
        self.assertTrue(result["a"]["stale"])
        self.assertIn("no advice for this session", result["a"]["error"])
        self.assertIn("advice failed for 1 of 1", error)

    def test_unchanged_sessions_cost_nothing(self):
        cache = {"a": {"fingerprint": "fa", "headline": "Cached"}}
        with mock.patch.object(advise, "_run_claude") as run:
            result, error, cost = advise.advise([session("a")], cache)
        run.assert_not_called()
        self.assertEqual(result["a"]["headline"], "Cached")
        self.assertEqual(cost, {"usd": 0.0, "calls": 0})


class RunClaude(unittest.TestCase):
    def run_with(self, stdout):
        proc = mock.Mock(returncode=0, stdout=stdout, stderr="")
        with mock.patch.object(advise.subprocess, "run", return_value=proc):
            return advise._run_claude("{}", "sonnet", 10)

    def test_cost_comes_from_the_reply(self):
        self.assertEqual(self.run_with(json.dumps({"result": "{}", "total_cost_usd": 0.0123})), ("{}", 0.0123))
        self.assertEqual(self.run_with(json.dumps({"result": "{}"})), ("{}", 0.0))

    def test_timeout_has_a_short_message(self):
        expired = advise.subprocess.TimeoutExpired(["claude", "-p", "--system-prompt", advise.SYSTEM_PROMPT], 300)
        with mock.patch.object(advise.subprocess, "run", side_effect=expired):
            with self.assertRaises(advise.AdviceTimeout) as caught:
                advise._run_claude("{}", "sonnet", 300)
        self.assertEqual(str(caught.exception), "claude -p timed out after 300 s")

    def test_failed_run_raises(self):
        proc = mock.Mock(returncode=1, stdout="", stderr="not logged in")
        with mock.patch.object(advise.subprocess, "run", return_value=proc):
            with self.assertRaises(RuntimeError):
                advise._run_claude("{}", "sonnet", 10)


if __name__ == "__main__":
    unittest.main()
