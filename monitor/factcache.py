"""Parsed-facts cache for session files, kept in state/facts.json (the monitor's own folder, never a session's).

A file whose size and modification time are unchanged is not read again. A JSONL transcript that only grew is
read from the end of the last complete line parsed before. The cache is dropped when the monitor's code changes.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TAIL = 64  # bytes before the saved offset that must still match for a resume
CHUNK = 4 << 20  # bytes read at a time
ZSTD_PYTHON = (3, 14)  # compression.zstd joined the standard library in 3.14


class ZstdUnavailable(RuntimeError):
    """A compressed (.zst) log, and this Python can't decompress it."""


def zstd_available() -> bool:
    try:
        from compression import zstd  # noqa: F401
    except ImportError:
        return False
    return True


def open_zstd(path: str):
    """A .zst file opened for reading text. Raises ZstdUnavailable, with what to do, on Python before 3.14."""
    try:
        from compression import zstd
    except ImportError:
        raise ZstdUnavailable(
            f"Its log is compressed (.zst), which needs Python {ZSTD_PYTHON[0]}.{ZSTD_PYTHON[1]} or newer to read; "
            f"the monitor runs Python {sys.version_info[0]}.{sys.version_info[1]}. Run ./afcc doctor.") from None
    return zstd.open(path, "rt", errors="replace")


def code_version() -> str:
    h = hashlib.sha256()
    for name in ("collect.py", "sources.py", "factcache.py"):
        try:
            with open(os.path.join(HERE, name), "rb") as fh:
                h.update(fh.read())
        except OSError:
            h.update(name.encode())
    return h.hexdigest()[:16]


def _filled(value) -> bool:
    return any(value.values()) if isinstance(value, dict) else any(value) if isinstance(value, list) else bool(value)


def _sig(path: str) -> list[int]:
    st = os.stat(path)
    return [st.st_size, st.st_mtime_ns]


class FactCache:
    def __init__(self, path: str | None = None):
        self.path = path
        self.version = code_version()
        self.files: dict[str, dict] = {}
        self.used: set[str] = set()
        self.changed = False
        if path:
            try:
                with open(path) as fh:
                    data = json.load(fh)
                if isinstance(data, dict) and data.get("version") == self.version:
                    self.files = data.get("files") or {}
            except (OSError, json.JSONDecodeError):
                pass

    def get(self, key: str) -> dict | None:
        self.used.add(key)
        return self.files.get(key)

    def put(self, key: str, value: dict) -> None:
        self.used.add(key)
        self.files[key] = value
        self.changed = True

    def memo(self, kind: str, path: str, fn, grows: bool = False):
        """fn() for the file, reused while the file is unchanged (or, with grows, a non-empty result is
        reused while the file has only grown: for facts from its first lines)."""
        key = f"{kind}:{path}"
        sig = _sig(path)
        saved = self.get(key)
        if saved and (saved["sig"] == sig or grows and _filled(saved["value"]) and saved["sig"][0] <= sig[0]):
            return saved["value"]
        value = fn()
        self.put(key, {"sig": sig, "value": value})
        return value

    def save(self) -> None:
        """Write the entries used this run; entries for files no longer watched are dropped."""
        if not self.path or not self.changed and set(self.files) <= self.used:
            return
        keep = {k: v for k, v in self.files.items() if k in self.used}
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = f"{self.path}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump({"version": self.version, "files": keep}, fh, ensure_ascii=False, default=str)
        os.replace(tmp, self.path)


def fold(path: str, kind: str, step, cache: FactCache | None = None) -> dict:
    """Run step(state, line) over every line of a JSONL file and return the final state.

    With a cache, the state after the last complete line is saved, and the next call only reads what was
    appended. A trailing line without a newline (still being written) is applied to a copy, so it is read
    again next time.
    """
    if path.endswith(".zst"):  # compressed: no byte offsets; reuse only while unchanged
        def whole():
            state: dict = {}
            with open_zstd(path) as fh:
                for line in fh:
                    step(state, line)
            return state
        return copy.deepcopy(cache.memo(kind, path, whole)) if cache is not None else whole()

    key = f"{kind}:{path}"
    sig = _sig(path)
    size = sig[0]
    saved = cache.get(key) if cache is not None else None
    if saved and saved["sig"] == sig and saved["offset"] == size:
        return copy.deepcopy(saved["state"])
    with open(path, "rb") as fh:
        state, offset = {}, 0
        if saved and saved["offset"] <= size:
            start = max(saved["offset"] - TAIL, 0)
            fh.seek(start)
            if fh.read(saved["offset"] - start).decode("latin-1") == saved["tail"]:
                state, offset = copy.deepcopy(saved["state"]), saved["offset"]
        fh.seek(offset)
        rest, left = b"", max(size - offset, 0)
        while left > 0:  # in chunks, so a large transcript doesn't sit in memory twice
            chunk = fh.read(min(CHUNK, left))
            if not chunk:
                break
            left -= len(chunk)
            data = rest + chunk
            cut = data.rfind(b"\n") + 1
            if cut:
                for raw in data[:cut - 1].split(b"\n"):
                    step(state, raw.decode("utf-8", errors="replace"))
                offset += cut
            rest = data[cut:]
        if cache is not None and (not saved or saved["sig"] != sig or saved["offset"] != offset):
            start = max(offset - TAIL, 0)
            fh.seek(start)
            tail = fh.read(offset - start).decode("latin-1")
            cache.put(key, {"sig": sig, "offset": offset, "tail": tail, "state": copy.deepcopy(state)})
    if rest:
        state = copy.deepcopy(state)
        step(state, rest.decode("utf-8", errors="replace"))
    return state
