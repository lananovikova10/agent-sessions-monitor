import json
import os
import tempfile
import time
import unittest
from unittest import mock

import helpers  # noqa: F401
import collect
import factcache
import sources

NOW = 1_800_000_000.0


def ts(off):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - off))


FIRST = [
    {"type": "ai-title", "aiTitle": "Demo task"},
    {"type": "user", "timestamp": ts(300), "cwd": "/tmp/demo-project", "message": {"content": "Please fix the login bug"}},
    {"type": "assistant", "timestamp": ts(200), "message": {"content": [
        {"type": "text", "text": "Looking into it."},
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "make test"}}]}},
]
MORE = [
    {"type": "user", "timestamp": ts(100), "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
    {"type": "assistant", "timestamp": ts(90), "message": {"content": [
        {"type": "text", "text": "Tests pass. Want me to open a PR?"}]}},
]


def jsonl(rows):
    return "".join(json.dumps(r) + "\n" for r in rows)


class Counting:
    """Wraps a step function and counts the lines it is given."""

    def __init__(self, step):
        self.step, self.n = step, 0

    def __call__(self, st, line):
        self.n += 1
        self.step(st, line)


class Fold(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "demo.jsonl")
        self.cache_path = os.path.join(self.dir.name, "state", "facts.json")

    def tearDown(self):
        self.dir.cleanup()

    def write(self, text, mode="w"):
        with open(self.path, mode) as fh:
            fh.write(text)

    def facts(self, cache=None):
        return collect._parse_claude_transcript(self.path, cache)

    def test_appended_lines_match_a_full_parse_and_only_new_lines_are_read(self):
        self.write(jsonl(FIRST))
        cache = factcache.FactCache(self.cache_path)
        self.assertEqual(self.facts(cache)["last_assistant"], "Looking into it.")
        self.write(jsonl(MORE), "a")
        step = Counting(collect._claude_step)
        st = factcache.fold(self.path, "claude", step, cache)
        self.assertEqual(step.n, len(MORE))
        self.assertEqual(st["last_assistant"], "Tests pass. Want me to open a PR?")
        self.assertEqual(self.facts(cache), self.facts())  # same as reading the whole file

    def test_unchanged_file_is_not_read(self):
        self.write(jsonl(FIRST))
        cache = factcache.FactCache(self.cache_path)
        self.facts(cache)
        step = Counting(collect._claude_step)
        factcache.fold(self.path, "claude", step, cache)
        self.assertEqual(step.n, 0)

    def test_cache_survives_a_new_process(self):
        self.write(jsonl(FIRST))
        cache = factcache.FactCache(self.cache_path)
        self.facts(cache)
        cache.save()
        again = factcache.FactCache(self.cache_path)
        step = Counting(collect._claude_step)
        factcache.fold(self.path, "claude", step, again)
        self.assertEqual(step.n, 0)

    def test_cache_from_other_code_is_dropped(self):
        self.write(jsonl(FIRST))
        os.makedirs(os.path.dirname(self.cache_path))
        with open(self.cache_path, "w") as fh:
            json.dump({"version": "old", "files": {f"claude:{self.path}": {"sig": [0, 0]}}}, fh)
        self.assertEqual(factcache.FactCache(self.cache_path).files, {})

    def test_rewritten_file_is_parsed_from_the_start(self):
        self.write(jsonl(FIRST + MORE))
        cache = factcache.FactCache(self.cache_path)
        self.facts(cache)
        other = [{"type": "user", "timestamp": ts(50), "message": {"content": "Start over with a new plan, " + "x" * 2000}}]
        self.write(jsonl(other))
        facts = self.facts(cache)
        self.assertTrue(facts["last_user"].startswith("Start over"))
        self.assertIsNone(facts["last_assistant"])
        self.assertEqual(facts, self.facts())

    def test_line_still_being_written(self):
        self.write(jsonl(FIRST) + json.dumps(MORE[1]))  # no newline yet
        cache = factcache.FactCache(self.cache_path)
        self.assertEqual(self.facts(cache)["last_assistant"], "Tests pass. Want me to open a PR?")
        self.write("\n" + jsonl([MORE[0]]), "a")
        self.assertEqual(self.facts(cache), self.facts())

    def test_small_chunks_give_the_same_facts(self):
        self.write(jsonl(FIRST + MORE) + json.dumps(MORE[0]))  # last line still being written
        cache = factcache.FactCache(self.cache_path)
        with mock.patch.object(factcache, "CHUNK", 7):
            chunked = self.facts(cache)
        self.assertEqual(chunked, self.facts())
        self.write("\n" + jsonl(MORE), "a")
        with mock.patch.object(factcache, "CHUNK", 5):
            self.assertEqual(self.facts(cache), self.facts())

    def test_unused_entries_are_dropped_on_save(self):
        self.write(jsonl(FIRST))
        cache = factcache.FactCache(self.cache_path)
        self.facts(cache)
        cache.save()
        later = factcache.FactCache(self.cache_path)
        later.changed = False
        later.save()  # nothing used this run
        self.assertEqual(factcache.FactCache(self.cache_path).files, {})

    def test_transcript_cwd(self):
        self.write(jsonl(FIRST))
        self.assertEqual(self.facts()["transcript_cwd"], "/tmp/demo-project")

    def test_codex_rollout_resumes(self):
        rows = [{"type": "session_meta", "timestamp": ts(400), "payload": {"cwd": "/tmp/demo-project"}},
                {"type": "event_msg", "timestamp": ts(300), "payload": {"type": "task_started"}},
                {"type": "response_item", "timestamp": ts(290), "payload": {
                    "type": "function_call", "call_id": "c1", "name": "shell", "arguments": "make test"}}]
        self.write(jsonl(rows))
        cache = factcache.FactCache(self.cache_path)
        facts = collect._parse_codex_rollout(self.path, cache)
        self.assertTrue(facts["turn_open"])
        self.assertEqual([p["tool"] for p in facts["pending"]], ["shell"])
        self.write(jsonl([{"type": "response_item", "timestamp": ts(200), "payload": {
            "type": "function_call_output", "call_id": "c1"}},
            {"type": "event_msg", "timestamp": ts(100), "payload": {
                "type": "task_complete", "last_agent_message": "Done: https://github.com/demo/repo/pull/3"}}]), "a")
        facts = collect._parse_codex_rollout(self.path, cache)
        self.assertFalse(facts["turn_open"])
        self.assertEqual(facts["pr_links"][0]["number"], 3)
        self.assertEqual(facts, collect._parse_codex_rollout(self.path))


class Memo(unittest.TestCase):
    def test_reused_while_unchanged_or_grown(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "demo.jsonl")
            with open(path, "w") as fh:
                fh.write("one\n")
            cache, calls = factcache.FactCache(), []

            def fn():
                calls.append(1)
                return ["/tmp/demo-project", "cli"]
            cache.memo("first-meta", path, fn, grows=True)
            with open(path, "a") as fh:
                fh.write("two\n")
            cache.memo("first-meta", path, fn, grows=True)
            self.assertEqual(len(calls), 1)
            cache.memo("other", path, fn)
            os.utime(path, ns=(1, 1))
            cache.memo("other", path, fn)
            self.assertEqual(len(calls), 3)

    def test_file_sessions_read_once_until_changed(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "demo.jsonl")
            rows = [{"type": "session_start", "cwd": "/tmp/demo-project", "title": "Demo"},
                    {"type": "message", "timestamp": ts(60), "message": {"role": "user", "content": "Add a test"}},
                    {"type": "message", "timestamp": ts(30), "message": {"role": "assistant", "content": "Added."}}]
            with open(path, "w") as fh:
                fh.write(jsonl(rows))
            cache = factcache.FactCache()
            entry = {"kind": "factory", "id": "demo", "path": path}
            first = sources.read_file_session(entry, cache)
            self.assertEqual(first, sources.read_file_session(entry))
            self.assertEqual(first["last_assistant"], "Added.")
            self.assertEqual(first["cwd"], "/tmp/demo-project")
            self.assertEqual(sources.read_file_session(entry, cache), first)
            self.assertEqual(len(cache.files), 1)


class CollectWithCache(unittest.TestCase):
    def test_same_sessions_with_and_without_cache(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(collect, "CLAUDE_DIR", d), \
                mock.patch.object(collect, "CODEX_DIR", d):
            proj = os.path.join(d, "projects", "-tmp-demo-project")
            os.makedirs(proj)
            path = os.path.join(proj, "abc.jsonl")
            with open(path, "w") as fh:
                fh.write(jsonl(FIRST + MORE))
            entries = [{"kind": "claude", "id": "abc", "path": path, "app": "CLI"}]
            cache = factcache.FactCache(os.path.join(d, "facts.json"))
            cold = collect.collect(entries, cache=cache)
            warm = collect.collect(entries, cache=cache)
            self.assertEqual(cold, collect.collect(entries))
            self.assertEqual(warm, cold)
            self.assertEqual(cold[0]["cwd"], "/tmp/demo-project")
            self.assertNotIn("transcript_cwd", cold[0])

    def test_warm_tick_is_fast(self):
        filler = {"type": "assistant", "timestamp": ts(150), "message": {"content": [{"type": "text", "text": "y" * 2000}]}}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(collect, "CLAUDE_DIR", d), \
                mock.patch.object(collect, "CODEX_DIR", d):
            proj = os.path.join(d, "projects", "-tmp-demo-project")
            os.makedirs(proj)
            entries = []
            for i in range(30):  # 30 transcripts of about 1 MB
                path = os.path.join(proj, f"s{i}.jsonl")
                with open(path, "w") as fh:
                    fh.write(jsonl(FIRST + [filler] * 500 + MORE))
                entries.append({"kind": "claude", "id": f"s{i}", "path": path})
            cache_path = os.path.join(d, "state", "facts.json")
            cache = factcache.FactCache(cache_path)
            collect.collect(entries, cache=cache)
            cache.save()
            started = time.perf_counter()
            warm = factcache.FactCache(cache_path)
            collect.collect(entries, cache=warm)
            warm.save()
            self.assertLess(time.perf_counter() - started, 0.3)


class CodexListing(unittest.TestCase):
    def test_rollout_from_listing_prefers_active_sessions(self):
        tid = "0000-demo"
        listing = [f"/x/archived_sessions/rollout-1-{tid}.jsonl",
                   f"/x/sessions/2026/01/01/rollout-a-{tid}.jsonl",
                   f"/x/sessions/2026/01/02/rollout-b-{tid}.jsonl.zst",
                   "/x/sessions/2026/01/02/rollout-b-other.jsonl"]
        self.assertEqual(collect._codex_rollout(tid, listing), f"/x/sessions/2026/01/02/rollout-b-{tid}.jsonl.zst")
        self.assertEqual(collect._codex_rollout(tid, listing[:1]), listing[0])
        self.assertIsNone(collect._codex_rollout("missing", listing))


if __name__ == "__main__":
    unittest.main()
