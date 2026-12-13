"""Login attempt limit per client IP (in memory).

An IP that reaches ``max_failures`` failed logins inside a sliding window of
``window_seconds`` is blocked for ``lockout_seconds``; while blocked, the
login form does not call SAP at all. The per-user limit is persistent and
lives in src/org/lockout.py.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable

MAX_TRACKED_KEYS = 50_000   # memory bound against floods of distinct keys


class _Limiter:
    def __init__(self, max_failures: int, window_seconds: float, lockout_seconds: float,
                 clock: Callable[[], float]) -> None:
        self.max_failures = max_failures
        self.window = window_seconds
        self.lockout = lockout_seconds
        self.clock = clock
        self._failures: dict[str, deque[float]] = {}
        self._blocked_until: dict[str, float] = {}

    def blocked(self, key: str) -> bool:
        until = self._blocked_until.get(key)
        if until is None:
            return False
        if self.clock() >= until:
            del self._blocked_until[key]
            self._failures.pop(key, None)
            return False
        return True

    def failure(self, key: str) -> None:
        now = self.clock()
        if len(self._failures) >= MAX_TRACKED_KEYS and key not in self._failures:
            self._prune(now)
        times = self._failures.setdefault(key, deque())
        times.append(now)
        while times and now - times[0] > self.window:
            times.popleft()
        if len(times) >= self.max_failures:
            self._blocked_until[key] = now + self.lockout
            times.clear()

    def clear(self, key: str) -> None:
        self._failures.pop(key, None)

    def _prune(self, now: float) -> None:
        for key in [k for k, t in self._failures.items() if not t or now - t[-1] > self.window]:
            del self._failures[key]
        for key in [k for k, u in self._blocked_until.items() if now >= u]:
            del self._blocked_until[key]


class LoginRateLimiter:
    """Per-IP limit only. The per-user limit is the persistent lockout of
    src/org/lockout.py (it must survive restarts and never expire)."""

    def __init__(self, *, max_per_ip: int, window_minutes: float, lockout_minutes: float,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._ips = _Limiter(max_per_ip, window_minutes * 60, lockout_minutes * 60, clock)
        self._lock = threading.Lock()

    def blocked(self, ip: str) -> bool:
        with self._lock:
            return self._ips.blocked(ip)

    def failure(self, ip: str) -> None:
        with self._lock:
            self._ips.failure(ip)
