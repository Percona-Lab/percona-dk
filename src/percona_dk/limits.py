"""Request size caps and a bounded pool for searches.

Searches are CPU-heavy (embedding, reranking), so a public server must cap
how many run at once and how long a caller waits. Document reads are plain
file reads and are only size-clamped, not pooled.
"""

import os
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

MAX_QUERY_CHARS = 500
MAX_TOP_K = 20
MAX_DOC_CHARS = 40000

DEFAULT_MAX_CONCURRENT = 4
DEFAULT_SEARCH_TIMEOUT_S = 10.0


class Busy(Exception):
    """All search slots are taken."""


class SearchTimeout(Exception):
    """The search did not finish within the timeout."""


class SearchPool:
    """Runs functions on at most `max_workers` threads, never queueing.

    A call that finds every slot taken raises `Busy` at once. A call that
    runs longer than `timeout_s` raises `SearchTimeout`; its worker keeps
    going in the background and frees its slot only when it finishes.
    """

    def __init__(self, max_workers: int, timeout_s: float) -> None:
        self.max_workers = max_workers
        self.timeout_s = timeout_s
        self._slots = threading.Semaphore(max_workers)
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="dk-search")

    def run(self, fn, *args, **kwargs):
        if not self._slots.acquire(blocking=False):
            raise Busy()
        try:
            future: Future = self._executor.submit(fn, *args, **kwargs)
        except BaseException:
            self._slots.release()
            raise
        # Fires exactly once, when the worker ends (success, error or late).
        future.add_done_callback(lambda _f: self._slots.release())
        try:
            return future.result(timeout=self.timeout_s)
        except FutureTimeout:
            # The worker may have finished between the wait expiring and
            # here, and on 3.11+ FutureTimeout is the builtin TimeoutError,
            # which fn may raise itself. A finished future decides the result.
            if future.done():
                exc = future.exception()
                if exc is None:
                    return future.result()
                raise exc from None
            raise SearchTimeout() from None


_pool: SearchPool | None = None
_pool_lock = threading.Lock()


def _env_number(name: str, default, cast):
    try:
        value = cast(os.environ.get(name, default))
    except ValueError:
        return default
    return value if value > 0 else default


def pool() -> SearchPool:
    """The process-wide search pool, built on first use from the env."""
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = SearchPool(
                _env_number("DK_MAX_CONCURRENT", DEFAULT_MAX_CONCURRENT, int),
                _env_number("DK_SEARCH_TIMEOUT_S", DEFAULT_SEARCH_TIMEOUT_S, float),
            )
        return _pool
