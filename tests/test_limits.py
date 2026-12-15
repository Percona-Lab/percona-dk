"""Request caps and the bounded search pool."""

import threading
import time

import pytest
from fastapi.testclient import TestClient

from percona_dk import limits, mcp_server, server
from percona_dk.limits import MAX_DOC_CHARS, Busy, SearchPool, SearchTimeout
from test_agent_tools import call_tool, corpus  # noqa: F401  (fixture, used by name)


def test_pool_busy_when_full():
    pool = SearchPool(1, 5)
    started, release = threading.Event(), threading.Event()
    t = threading.Thread(target=lambda: pool.run(lambda: (started.set(), release.wait(5))))
    t.start()
    assert started.wait(2)
    try:
        with pytest.raises(Busy):
            pool.run(lambda: 1)
    finally:
        release.set()
        t.join()


def test_pool_timeout():
    pool = SearchPool(1, 0.05)
    with pytest.raises(SearchTimeout):
        pool.run(time.sleep, 0.5)


def test_pool_slot_released_after_timed_out_worker_finishes():
    pool = SearchPool(1, 0.05)
    with pytest.raises(SearchTimeout):
        pool.run(time.sleep, 0.3)
    with pytest.raises(Busy):  # worker still running, slot still held
        pool.run(lambda: 1)
    time.sleep(0.5)
    assert pool.run(lambda: 42) == 42


def test_pool_propagates_exception_and_frees_slot():
    pool = SearchPool(1, 5)

    def boom():
        raise ValueError("nope")

    with pytest.raises(ValueError, match="nope"):
        pool.run(boom)
    assert pool.run(lambda: "ok") == "ok"


def test_pool_reraises_builtin_timeout_from_fn_unchanged():
    pool = SearchPool(1, 5)

    def boom():
        raise TimeoutError("from fn")

    with pytest.raises(TimeoutError, match="from fn") as exc:
        pool.run(boom)
    assert not isinstance(exc.value, SearchTimeout)
    assert pool.run(lambda: "ok") == "ok"


def test_pool_singleton_reads_env(monkeypatch):
    monkeypatch.setattr(limits, "_pool", None)
    monkeypatch.setenv("DK_MAX_CONCURRENT", "2")
    monkeypatch.setenv("DK_SEARCH_TIMEOUT_S", "3")
    p = limits.pool()
    assert p is limits.pool()
    assert (p.max_workers, p.timeout_s) == (2, 3.0)


class _FakePool:
    def __init__(self, exc):
        self.exc = exc

    def run(self, *a, **k):
        raise self.exc


@pytest.mark.usefixtures("corpus")
def test_rest_query_too_long_422():
    r = TestClient(server.app).post("/search", json={"query": "x" * 501})
    assert r.status_code == 422


@pytest.mark.usefixtures("corpus")
def test_rest_top_k_over_20_422():
    r = TestClient(server.app).post("/search", json={"query": "backup", "top_k": 21})
    assert r.status_code == 422


@pytest.mark.usefixtures("corpus")
def test_rest_get_query_too_long_422():
    assert TestClient(server.app).get("/search", params={"q": "x" * 501}).status_code == 422


@pytest.mark.usefixtures("corpus")
def test_rest_busy_429_retry_after(monkeypatch):
    monkeypatch.setattr(limits, "pool", lambda: _FakePool(Busy()))
    c = TestClient(server.app)
    for r in (c.post("/search", json={"query": "backup"}),
              c.get("/search", params={"q": "backup"})):
        assert r.status_code == 429
        assert r.headers["Retry-After"] == "2"


@pytest.mark.usefixtures("corpus")
def test_rest_timeout_504(monkeypatch):
    monkeypatch.setattr(limits, "pool", lambda: _FakePool(SearchTimeout()))
    assert TestClient(server.app).post("/search", json={"query": "backup"}).status_code == 504


@pytest.mark.usefixtures("corpus")
def test_mcp_query_too_long_message():
    out = call_tool("search_percona_docs", query="x" * 501)
    assert out == "Error: query is longer than 500 characters."


@pytest.mark.usefixtures("corpus")
def test_mcp_busy_and_timeout_messages(monkeypatch):
    monkeypatch.setattr(limits, "pool", lambda: _FakePool(Busy()))
    assert call_tool("search_percona_docs", query="backup") == \
        "Error: server busy, retry in a few seconds."
    monkeypatch.setattr(limits, "pool", lambda: _FakePool(SearchTimeout()))
    assert call_tool("search_percona_docs", query="backup") == "Error: search timed out."


@pytest.mark.usefixtures("corpus")
def test_doc_max_chars_clamped():
    out = call_tool("get_percona_doc", repo="percona/percona-toolkit",
                    path="docs/pt-online-schema-change.md", max_chars=10**6)
    assert MAX_DOC_CHARS < len(out) < MAX_DOC_CHARS + 600
    assert "offset" in out.lower()


@pytest.mark.usefixtures("corpus")
def test_rest_doc_max_chars_clamped():
    r = TestClient(server.app).get(
        "/document/percona_percona-toolkit/docs/pt-online-schema-change.md",
        params={"max_chars": 10**6})
    assert r.status_code == 200
    assert len(r.json()["content"]) < MAX_DOC_CHARS + 600


@pytest.mark.usefixtures("corpus")
def test_health_not_guarded(monkeypatch):
    monkeypatch.setattr(limits, "pool", lambda: _FakePool(Busy()))
    assert TestClient(server.app).get("/health").status_code == 200
    assert TestClient(mcp_server.mcp.http_app()).get("/health").status_code == 200


class _BoundaryFuture:
    """A future whose timed wait expires just as the worker finishes."""

    def __init__(self, value=None, exc=None) -> None:
        self.value, self.exc = value, exc

    def add_done_callback(self, fn) -> None:
        fn(self)

    def result(self, timeout=None):
        if timeout is not None:
            raise TimeoutError()  # the pool's own wait timed out
        if self.exc is not None:
            raise self.exc
        return self.value

    def done(self) -> bool:
        return True

    def exception(self, timeout=None):
        return self.exc


class _FakeExecutor:
    def __init__(self, future) -> None:
        self.future = future

    def submit(self, fn, *args, **kwargs):
        return self.future


def test_pool_returns_value_when_worker_finishes_at_timeout_boundary():
    pool = SearchPool(1, 5)
    pool._executor = _FakeExecutor(_BoundaryFuture(value=42))
    assert pool.run(lambda: None) == 42
    pool._executor = _FakeExecutor(_BoundaryFuture(exc=TimeoutError("from fn")))
    with pytest.raises(TimeoutError, match="from fn") as exc:
        pool.run(lambda: None)
    assert not isinstance(exc.value, SearchTimeout)
    pool._executor = _FakeExecutor(_BoundaryFuture(exc=ValueError("boom")))
    with pytest.raises(ValueError, match="boom"):
        pool.run(lambda: None)
