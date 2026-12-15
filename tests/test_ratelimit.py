"""Per-client rate limits: the limiter itself, MCP tools and REST routes."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from fastmcp import Client

from percona_dk import limits, mcp_server, ratelimit, server
from test_agent_tools import call_tool, corpus  # noqa: F401  (fixture)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_allows_up_to_limit_then_refuses():
    clock = FakeClock()
    rl = ratelimit.RateLimiter(3, 60, clock=clock)
    assert [rl.allow("a") for _ in range(3)] == [True, True, True]
    assert rl.allow("a") is False
    clock.now += 61
    assert rl.allow("a") is True


def test_keys_independent():
    rl = ratelimit.RateLimiter(1, 60, clock=FakeClock())
    assert rl.allow("a") is True
    assert rl.allow("a") is False
    assert rl.allow("b") is True


def test_local_key_never_limited():
    rl = ratelimit.RateLimiter(1, 60, clock=FakeClock())
    assert all(rl.allow("local") for _ in range(10))


def test_refused_calls_are_not_recorded():
    clock = FakeClock()
    rl = ratelimit.RateLimiter(1, 60, clock=clock)
    rl.allow("a")
    clock.now += 30
    for _ in range(5):
        assert rl.allow("a") is False
    clock.now += 31  # first call is now 61 s old
    assert rl.allow("a") is True


def test_retry_after_is_seconds_to_oldest_expiry_rounded_up():
    clock = FakeClock()
    rl = ratelimit.RateLimiter(2, 60, clock=clock)
    rl.allow("a")
    clock.now += 10.2
    rl.allow("a")
    assert rl.retry_after("a") == 50  # 60 - 10.2 = 49.8 -> 50
    clock.now += 49.7  # 0.1 s left
    assert rl.retry_after("a") == 1
    assert rl.retry_after("unknown") == 1


def test_lru_bounded_and_evicts_oldest():
    rl = ratelimit.RateLimiter(1, 60, clock=FakeClock())
    for i in range(ratelimit.MAX_KEYS + 50):
        rl.allow(f"k{i}")
    assert len(rl._hits) == ratelimit.MAX_KEYS
    assert "k0" not in rl._hits and "k49" not in rl._hits
    assert f"k{ratelimit.MAX_KEYS + 49}" in rl._hits


def test_recently_used_key_survives_eviction():
    rl = ratelimit.RateLimiter(5, 60, clock=FakeClock())
    rl.allow("keep")
    for i in range(ratelimit.MAX_KEYS + 50):
        rl.allow(f"k{i}")
        rl.allow("keep")
    assert "keep" in rl._hits


def test_churn_is_linear():
    import time as _t
    rl = ratelimit.RateLimiter(1, 60, clock=FakeClock())
    start = _t.perf_counter()
    for i in range(20_000):
        rl.allow(f"k{i}")
    assert _t.perf_counter() - start < 2.0


def test_allow_all_needs_room_on_every_key_and_records_none_on_refusal():
    clock = FakeClock()
    rl = ratelimit.RateLimiter(2, 60, clock=clock)
    rl.allow("ip")
    rl.allow("ip")
    assert rl.allow_all(["ip", "s1"]) is False
    assert "s1" not in rl._hits  # nothing recorded on refusal
    assert rl.allow_all(["ip2", "s1"]) is True
    assert len(rl._hits["ip2"]) == len(rl._hits["s1"]) == 1


def test_retry_after_all_is_max_over_keys():
    clock = FakeClock()
    rl = ratelimit.RateLimiter(1, 60, clock=clock)
    rl.allow("a")
    clock.now += 20
    rl.allow("b")
    assert rl.retry_after_all(["a", "b"]) == 60
    assert rl.retry_after_all(["a"]) == 40


def test_allow_all_local_unlimited():
    rl = ratelimit.RateLimiter(1, 60, clock=FakeClock())
    assert all(rl.allow_all(["local"]) for _ in range(5))


def test_search_limiter_env(monkeypatch):
    monkeypatch.setenv("DK_CLIENT_RATE_PER_MIN", "2")
    rl = ratelimit.search_limiter()
    assert [rl.allow("a") for _ in range(3)] == [True, True, False]
    assert ratelimit.search_limiter() is rl


@pytest.mark.parametrize("bad", ["abc", "0", "-5", ""])
def test_search_limiter_invalid_env_defaults_to_120(monkeypatch, bad):
    monkeypatch.setenv("DK_CLIENT_RATE_PER_MIN", bad)
    rl = ratelimit.search_limiter()
    assert [rl.allow("a") for _ in range(121)].count(True) == 120


def test_feedback_limiter_is_5_per_hour():
    rl = ratelimit.feedback_limiter()
    assert [rl.allow("a") for _ in range(6)].count(True) == 5


def call_tools(*calls) -> list[str]:
    """Run (name, args) calls in ONE MCP session, so they share a session key."""
    async def _run():
        async with Client(mcp_server.mcp) as c:
            return [(await c.call_tool(n, a)).content[0].text for n, a in calls]
    return asyncio.run(_run())


class _PoolAfterTwo:
    """Real pool for the first call; fails the test if asked again."""

    def __init__(self, real) -> None:
        self.real, self.calls = real, 0

    def __call__(self):
        self.calls += 1
        if self.calls > 1:
            pytest.fail("pool used after rate limit refused")
        return self.real()


def _as_remote(monkeypatch, ip="203.0.113.7"):
    monkeypatch.setenv("DK_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setattr(
        mcp_server, "request_context", lambda: ({"x-forwarded-for": ip}, "10.0.0.1"))


def call_tools_per_session(*calls) -> list[str]:
    """Each call in its own MCP session (distinct session ids)."""
    return [call_tools(c)[0] for c in calls]


def test_new_sessions_from_same_ip_share_budget(monkeypatch):
    _as_remote(monkeypatch)
    call = ("give_feedback", {"message": "m", "category": "other"})
    outs = call_tools_per_session(*[call] * 6)
    assert all(o.startswith("Thanks") for o in outs[:5])
    assert outs[5] == "Error: rate limit reached, retry later."


@pytest.mark.usefixtures("corpus")
def test_search_budget_shared_across_sessions_same_ip(monkeypatch):
    monkeypatch.setenv("DK_CLIENT_RATE_PER_MIN", "3")
    _as_remote(monkeypatch)
    call = ("get_percona_doc", {"repo": "nope", "path": "x.md"})
    outs = call_tools_per_session(*[call] * 4)
    assert all(o.startswith("Error: Repo") for o in outs[:3])
    assert outs[3] == "Error: rate limit reached, retry later."


def test_different_ips_with_different_sessions_independent(monkeypatch):
    call = ("give_feedback", {"message": "m", "category": "other"})
    _as_remote(monkeypatch, "203.0.113.7")
    assert all(o.startswith("Thanks") for o in call_tools_per_session(*[call] * 5))
    _as_remote(monkeypatch, "203.0.113.8")
    assert call_tools_per_session(call)[0].startswith("Thanks")


def test_mcp_feedback_sixth_in_hour_refused(monkeypatch, tmp_path):
    _as_remote(monkeypatch)
    call = ("give_feedback", {"message": "m", "category": "other"})
    outs = call_tools(*[call] * 6)
    assert all(o.startswith("Thanks") for o in outs[:5])
    assert outs[5] == "Error: rate limit reached, retry later."


def test_rate_limit_key_without_request_is_local(monkeypatch):
    # stdio / in-memory client: no HTTP request, so never limited, no crash.
    monkeypatch.setenv("DK_CLIENT_RATE_PER_MIN", "1")
    outs = [call_tool("give_feedback", message="m", category="other") for _ in range(7)]
    assert all(o.startswith("Thanks") for o in outs)


@pytest.mark.usefixtures("corpus")
def test_mcp_search_and_doc_share_limit_and_checked_before_pool(monkeypatch):
    monkeypatch.setenv("DK_CLIENT_RATE_PER_MIN", "2")
    _as_remote(monkeypatch)
    search = ("search_percona_docs", {"query": "backup"})
    doc = ("get_percona_doc", {"repo": "nope", "path": "x.md"})
    # Pool must not be touched once refused (calls 3 and 4).
    monkeypatch.setattr(
        "percona_dk.limits.pool", _PoolAfterTwo(limits.pool))
    out = call_tools(search, doc, search, doc)
    assert not out[0].startswith("Error")
    assert out[1].startswith("Error: Repo")
    assert out[2:] == ["Error: rate limit reached, retry later."] * 2


@pytest.mark.usefixtures("corpus")
def test_mcp_list_versions_not_limited(monkeypatch):
    monkeypatch.setenv("DK_CLIENT_RATE_PER_MIN", "1")
    _as_remote(monkeypatch)
    for _ in range(3):
        assert not call_tool("list_versions", product="pxb").startswith("Error: rate")


def test_rest_feedback_429_after_5():
    c = TestClient(server.app)
    body = {"message": "m", "category": "other"}
    assert [c.post("/feedback", json=body).status_code for _ in range(5)] == [200] * 5
    r = c.post("/feedback", json=body)
    assert r.status_code == 429
    assert 1 <= int(r.headers["Retry-After"]) <= 3600


@pytest.mark.usefixtures("corpus")
def test_rest_search_and_document_routes_limited(monkeypatch):
    monkeypatch.setenv("DK_CLIENT_RATE_PER_MIN", "1")
    c = TestClient(server.app)
    assert c.post("/search", json={"query": "backup"}).status_code == 200
    monkeypatch.setattr("percona_dk.limits.pool", lambda: pytest.fail("pool used"))
    for r in (c.post("/search", json={"query": "backup"}),
              c.get("/search", params={"q": "backup"}),
              c.get("/document", params={"url": "https://x"}),
              c.get("/document/pxb-docs/a.md")):
        assert r.status_code == 429
        assert 1 <= int(r.headers["Retry-After"]) <= 60


@pytest.mark.usefixtures("corpus")
def test_rest_clients_independent_and_unlimited_routes(monkeypatch):
    monkeypatch.setenv("DK_CLIENT_RATE_PER_MIN", "1")
    monkeypatch.setenv("DK_TRUST_PROXY_HEADERS", "1")
    c = TestClient(server.app)
    h1, h2 = {"cf-connecting-ip": "198.51.100.1"}, {"cf-connecting-ip": "198.51.100.2"}
    assert c.get("/document/pxb-docs/a.md", headers=h1).status_code != 429
    assert c.get("/document/pxb-docs/a.md", headers=h1).status_code == 429
    assert c.get("/document/pxb-docs/a.md", headers=h2).status_code != 429
    for path in ("/health", "/stats", "/versions/pxb"):
        for _ in range(3):
            assert c.get(path, headers=h1).status_code != 429


# --- real streamable-http transport (no request_context monkeypatching) -------

@pytest.fixture
def http_mcp_url():
    """Serve mcp.http_app(streamable-http) with uvicorn on a free local port."""
    import socket
    import threading
    import time

    import uvicorn

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = mcp_server.mcp.http_app(transport="streamable-http")
    srv = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, access_log=False, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 10
    while not srv.started:
        if time.monotonic() > deadline:
            pytest.fail("uvicorn did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    srv.should_exit = True
    t.join(5)


def _feedback_in_new_sessions(url, header_sets) -> list[str]:
    from fastmcp.client.transports import StreamableHttpTransport

    async def _one(headers):
        async with Client(StreamableHttpTransport(url, headers=headers)) as c:
            r = await c.call_tool("give_feedback", {"message": "m", "category": "other"})
            return r.content[0].text

    async def _all():
        return [await _one(h) for h in header_sets]
    return asyncio.run(_all())


def test_real_http_spoofed_headers_ignored_without_trust(monkeypatch, http_mcp_url):
    monkeypatch.delenv("DK_TRUST_PROXY_HEADERS", raising=False)
    hs = [{"cf-connecting-ip": f"198.51.100.{i}"} for i in range(6)]
    outs = _feedback_in_new_sessions(http_mcp_url, hs)
    assert all(o.startswith("Thanks") for o in outs[:5])
    assert outs[5] == "Error: rate limit reached, retry later."


def test_real_http_trusted_proxy_headers_key_by_client_ip(monkeypatch, http_mcp_url):
    monkeypatch.setenv("DK_TRUST_PROXY_HEADERS", "1")
    distinct = [{"cf-connecting-ip": f"198.51.100.{i}"} for i in range(6)]
    assert all(o.startswith("Thanks")
               for o in _feedback_in_new_sessions(http_mcp_url, distinct))
    same = [{"cf-connecting-ip": "203.0.113.50"}] * 6
    outs = _feedback_in_new_sessions(http_mcp_url, same)
    assert all(o.startswith("Thanks") for o in outs[:5])
    assert outs[5] == "Error: rate limit reached, retry later."
