"""Persistent verification results and coordination shared by import processes."""

import asyncio
import functools
import hashlib
import json
import os
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock
from uuid import uuid4
from weakref import WeakKeyDictionary


RULES = 2
WORKERS = max(1, int(os.getenv("YANDEX_IMPORT_WORKERS", "5")))
SOURCE_LIMITS = {
    "soundcloud": max(1, int(os.getenv("IMPORT_SOUNDCLOUD_LIMIT", "5"))),
    "hitmo": max(1, int(os.getenv("IMPORT_HITMO_LIMIT", "3"))),
    "fkcensor": max(1, int(os.getenv("IMPORT_FKCENSOR_LIMIT", "3"))),
}
metrics = ContextVar("import_metrics", default=None)
_timing_lock = Lock()
_loop_slots = WeakKeyDictionary()


class Profile:
    def __init__(self):
        self.seconds = Counter()
        self.calls = Counter()

    def add(self, stage, elapsed):
        with _timing_lock:
            self.seconds[stage] += elapsed
            self.calls[stage] += 1


@contextmanager
def measure(stage):
    profile = metrics.get()
    started = time.monotonic()
    try:
        yield
    finally:
        if profile:
            profile.add(stage, time.monotonic() - started)


def timed(stage):
    def decorate(func):
        if asyncio.iscoroutinefunction(func):
            @functools.wraps(func)
            async def run(*args, **kwargs):
                with measure(stage):
                    return await func(*args, **kwargs)
        else:
            @functools.wraps(func)
            def run(*args, **kwargs):
                with measure(stage):
                    return func(*args, **kwargs)
        return run
    return decorate


class ImportState:
    def __init__(self, catalog):
        self.filename = str(Path(catalog).resolve()) + ".import-state.sqlite3"
        with closing(self.connect()) as conn:
            conn.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS outcomes (
                    key TEXT PRIMARY KEY, result TEXT NOT NULL, expires REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS leases (
                    scope TEXT NOT NULL, slot INTEGER NOT NULL, token TEXT NOT NULL, expires REAL NOT NULL,
                    PRIMARY KEY(scope, slot)
                );
            """)

    def connect(self):
        return sqlite3.connect(self.filename, timeout=5, isolation_level=None)

    @timed("state_sqlite")
    def read(self, key):
        with closing(self.connect()) as conn:
            row = conn.execute("SELECT result,expires FROM outcomes WHERE key=? AND expires>?",
                               (key, time.time())).fetchone()
        return row

    @timed("state_sqlite")
    def write(self, key, result, ttl):
        expires = time.time() + ttl
        with closing(self.connect()) as conn:
            conn.execute("INSERT OR REPLACE INTO outcomes VALUES (?, ?, ?)", (key, result, expires))
        return expires

    def extend_pause(self, provider, result, ttl):
        with closing(self.connect()) as conn:
            conn.execute("""
                INSERT INTO outcomes VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET result=excluded.result, expires=excluded.expires
                WHERE excluded.expires > outcomes.expires
            """, (f"source-pause:{provider}", result, time.time() + ttl))

    @timed("state_sqlite")
    def claim(self, scope, limit=1):
        now = time.time()
        with closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            busy = {row[0] for row in conn.execute(
                "SELECT slot FROM leases WHERE scope=? AND expires>?", (scope, now),
            )}
            slot = next((number for number in range(limit) if number not in busy), None)
            if slot is None:
                return None
            token = uuid4().hex
            conn.execute("INSERT OR REPLACE INTO leases VALUES (?, ?, ?, ?)", (scope, slot, token, now + 900))
            conn.commit()
            return token

    def release(self, scope, token):
        with closing(self.connect()) as conn:
            conn.execute("DELETE FROM leases WHERE scope=? AND token=?", (scope, token))


def cache_key(kind, *parts):
    data = json.dumps((RULES, *parts), ensure_ascii=False, separators=(",", ":")).encode()
    return f"{kind}:{hashlib.sha256(data).hexdigest()}"


def file_signature(path):
    try:
        status = Path(path).stat()
    except OSError:
        return None
    return status.st_size, status.st_mtime_ns, status.st_ctime_ns, status.st_ino, status.st_dev


def catalog_state():
    from backend import database

    return _state(str(Path(database.DB_PATH).resolve()))


@functools.lru_cache(maxsize=16)
def _state(catalog):
    return ImportState(catalog)


def transient(result):
    return any(word in (result or "") for word in (
        "http_403", "http_429", "cooldown", "timeout", "unavailable", "forbidden", "source_busy", "download_error",
        "network", "circuit_breaker", "negative_cache_hit", "rate_limited",
    )) or bool(re.search(r"\bhttp_5\d\d\b", result or ""))


def import_retry_delay(issue):
    reason = (issue or "").rsplit(":", 1)[-1].strip()
    return {"circuit_breaker": 300, "circuit_breaker_open": 300, "timeout": 120,
            "rate_limited": 300, "soundcloud_rate_limited": 300,
            "negative_cache_hit": 86400, "hitmo_not_found": 86400}.get(reason)


def soundcloud_rate_limited(issue):
    return "rate_limited" in (issue or "") or "http_429" in (issue or "")


def _source_pause_issue(provider, issue):
    if provider == "soundcloud" and soundcloud_rate_limited(issue):
        return "rate_limited"
    return f"{issue}_cooldown"


def mark(stage):
    if profile := metrics.get():
        profile.add(stage, 0)


_hitmo_metrics = Counter()
_hitmo_metrics_lock = Lock()


def record_hitmo_event(event):
    mark(event)
    with _hitmo_metrics_lock:
        _hitmo_metrics[event] += 1


def get_hitmo_metrics():
    with _hitmo_metrics_lock:
        return dict(_hitmo_metrics)


def rejected_candidate_key(provider, url, match):
    return cache_key("rejected_candidate", provider, url, match.artist, match.title, match.duration_ms)


def record_source_result(state, provider, issue):
    if provider == "soundcloud":
        # The HTTP layer records the precise pause and Retry-After.
        return
    if issue in {"http_403", "http_429", "forbidden"}:
        state.write(f"source-pause:{provider}", issue, 120)


def source_slots(provider):
    loop = asyncio.get_running_loop()
    slots = _loop_slots.setdefault(loop, {})
    if provider not in slots:
        slots[provider] = asyncio.Semaphore(SOURCE_LIMITS[provider])
    return slots[provider]


def source_stage(provider):
    def decorate(func):
        @functools.wraps(func)
        async def run(*args, **kwargs):
            state = catalog_state()
            pause = state.read(f"source-pause:{provider}")
            if pause:
                return None, _source_pause_issue(provider, pause[0]), None
            scope = f"source:{provider}"
            slots = source_slots(provider)
            with measure("source_wait"):
                await slots.acquire()
            try:
                pause = state.read(f"source-pause:{provider}")
                if pause:
                    return None, _source_pause_issue(provider, pause[0]), None
                token = state.claim(scope, SOURCE_LIMITS[provider])
                if not token:
                    return None, "source_busy", None
                try:
                    result = await func(*args, **kwargs)
                    record_source_result(state, provider, result[1])
                    return result
                finally:
                    state.release(scope, token)
            finally:
                slots.release()
        return run
    return decorate
