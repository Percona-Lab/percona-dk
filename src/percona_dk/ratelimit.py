"""Per-client sliding-window rate limits.

Cloudflare limits per IP at the edge; these limits are per client key (see
privacy.client_key) and protect the search pool and the feedback file from
one noisy client. In memory, per process. The "local" key (stdio, in-memory
client, no HTTP request) is never limited; HTTP callers with no IP and no
session share the limited "anon" key.
"""

import math
import os
import threading
import time
from collections import OrderedDict, deque

from percona_dk.privacy import LOCAL_KEY
MAX_KEYS = 10_000

DEFAULT_SEARCH_PER_MIN = 120
SEARCH_WINDOW_S = 60.0
FEEDBACK_LIMIT = 5
FEEDBACK_WINDOW_S = 3600.0

RATE_LIMIT_MESSAGE = "Error: rate limit reached, retry later."


class RateLimiter:
    """At most `limit` allowed calls per key within any `window_s` seconds.

    Keys live in an LRU of at most MAX_KEYS entries; the least recently used
    key is dropped when a new one would exceed that.
    """

    def __init__(self, limit: int, window_s: float, clock=time.monotonic) -> None:
        self.limit = limit
        self.window_s = window_s
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def allow(self, key: str) -> bool:
        return self.allow_all([key])

    def allow_all(self, keys: list[str]) -> bool:
        """True and one hit recorded on every key if all have room; else False, nothing recorded."""
        if LOCAL_KEY in keys:
            return True
        with self._lock:
            now = self._clock()
            if any(len(self._window(k, now)) >= self.limit for k in keys):
                return False
            for k in keys:
                hits = self._hits.get(k)
                if hits is None:
                    if len(self._hits) >= MAX_KEYS:
                        self._hits.popitem(last=False)
                    hits = self._hits[k] = deque()
                hits.append(now)
                self._hits.move_to_end(k)
            return True

    def retry_after(self, key: str) -> int:
        return self.retry_after_all([key])

    def retry_after_all(self, keys: list[str]) -> int:
        """Seconds until every key has room again (>= 1): the max over keys."""
        with self._lock:
            now = self._clock()
            waits = []
            for k in keys:
                hits = self._window(k, now)
                if len(hits) >= self.limit:
                    waits.append(math.ceil(hits[0] + self.window_s - now))
            return max([1, *waits])

    def _window(self, key: str, now: float) -> deque[float]:
        """The key's hits within the window (empty if unknown); refreshes its LRU slot."""
        hits = self._hits.get(key)
        if hits is None:
            return deque()
        while hits and now - hits[0] >= self.window_s:
            hits.popleft()
        self._hits.move_to_end(key)
        return hits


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
