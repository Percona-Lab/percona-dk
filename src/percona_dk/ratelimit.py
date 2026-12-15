"""Per-client sliding-window rate limits.

Cloudflare limits per IP at the edge; these limits are per client key (see
privacy.client_key) and protect the search pool and the feedback file from
one noisy client. In memory, per process. The "local" key (stdio, in-memory
client) is never limited.
"""

import math
import os
import threading
import time
from collections import deque

LOCAL_KEY = "local"
MAX_KEYS = 10_000

DEFAULT_SEARCH_PER_MIN = 120
SEARCH_WINDOW_S = 60.0
FEEDBACK_LIMIT = 5
FEEDBACK_WINDOW_S = 3600.0

RATE_LIMIT_MESSAGE = "Error: rate limit reached, retry later."


class RateLimiter:
    """At most `limit` allowed calls per key within any `window_s` seconds."""

    def __init__(self, limit: int, window_s: float, clock=time.monotonic) -> None:
        self.limit = limit
        self.window_s = window_s
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str) -> bool:
        """Record a call and return True, or return False (nothing recorded)."""
        if key == LOCAL_KEY:
            return True
        with self._lock:
            now = self._clock()
            if len(self._hits) > MAX_KEYS:
                self._evict_idle(now)
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= self.window_s:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            return True

    def retry_after(self, key: str) -> int:
        """Seconds until the oldest call in the window expires (>= 1)."""
        with self._lock:
            hits = self._hits.get(key)
            if not hits:
                return 1
            remaining = hits[0] + self.window_s - self._clock()
            return max(1, math.ceil(remaining))

    def _evict_idle(self, now: float) -> None:
        idle = 2 * self.window_s
        stale = [k for k, h in self._hits.items() if not h or now - h[-1] > idle]
        for k in stale:
            del self._hits[k]


_search: RateLimiter | None = None
_feedback: RateLimiter | None = None
_lock = threading.Lock()


def _per_min_from_env() -> int:
    try:
        value = int(os.environ.get("DK_CLIENT_RATE_PER_MIN", ""))
    except ValueError:
        return DEFAULT_SEARCH_PER_MIN
    return value if value >= 1 else DEFAULT_SEARCH_PER_MIN


def search_limiter() -> RateLimiter:
    """Limiter for search and document calls, built on first use from the env."""
    global _search
    with _lock:
        if _search is None:
            _search = RateLimiter(_per_min_from_env(), SEARCH_WINDOW_S)
        return _search


def feedback_limiter() -> RateLimiter:
    global _feedback
    with _lock:
        if _feedback is None:
            _feedback = RateLimiter(FEEDBACK_LIMIT, FEEDBACK_WINDOW_S)
        return _feedback
