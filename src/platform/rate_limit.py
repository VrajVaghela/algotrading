"""Simple in-memory sliding-window rate limits (per process)."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from threading import Lock


class RateLimiter:
    def __init__(self, limit: int, window_sec: float):
        self.limit = limit
        self.window = window_sec
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            cutoff = now - self.window
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True


# Conservative defaults for multi-user private apps
AUTH_LIMITER = RateLimiter(limit=20, window_sec=60)
UPLOAD_LIMITER = RateLimiter(limit=15, window_sec=60)
BACKTEST_LIMITER = RateLimiter(limit=30, window_sec=60)


def client_key() -> str:
    from flask import request

    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return forwarded or (request.remote_addr or "unknown")
