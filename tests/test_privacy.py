"""Privacy: client identity, IP handling and log redaction."""

import logging
from datetime import date

from fastapi.testclient import TestClient
from fastmcp import Client

from percona_dk import privacy, server
from tests.test_agent_tools import call_tool, corpus  # noqa: F401


def test_client_ip_prefers_cf_connecting_ip():
    headers = {"cf-connecting-ip": "198.51.100.7", "x-forwarded-for": "10.0.0.1"}
    assert privacy.client_ip(headers, "10.0.0.2") == "198.51.100.7"


def test_client_ip_falls_back_to_forwarded_then_peer():
    assert privacy.client_ip({"x-forwarded-for": "10.0.0.1, 10.0.0.9"}, "10.0.0.2") == "10.0.0.1"
    assert privacy.client_ip({}, "10.0.0.2") == "10.0.0.2"
    assert privacy.client_ip({}, None) is None


def test_truncate_ipv4():
    assert privacy.truncate_ip("203.0.113.57") == "203.0.113.0/24"


def test_truncate_ipv6():
    assert privacy.truncate_ip("2001:db8:1:2:3:4:5:6") == "2001:db8:1::/48"


def test_daily_hash_rotates():
    s = b"k"
    a = privacy.daily_hash("198.51.100.7", date(2026, 1, 1), s)
    assert a == privacy.daily_hash("198.51.100.7", date(2026, 1, 1), s)
    assert a != privacy.daily_hash("198.51.100.7", date(2026, 1, 2), s)
    assert len(a) == 16


def test_redacted_headers_drop_authorization_and_cookie():
    out = privacy.redacted_headers({
        "Authorization": "Bearer x", "cookie": "a=b", "User-Agent": "ua",
        "mcp-protocol-version": "1", "content-length": "5", "cf-connecting-ip": "1.2.3.4",
    })
    assert out == {"user-agent": "ua", "mcp-protocol-version": "1", "content-length": "5"}


def test_client_key_variants():
    h = {"cf-connecting-ip": "198.51.100.7"}
    assert privacy.client_key(h, None, "abc") == "s:abc"
    assert privacy.client_key(h, None, None).startswith("ip:")
    assert privacy.client_key({}, None, None) == "local"


def test_client_key_local_without_http_request_even_with_session():
    assert privacy.client_key(None, None, "abc") == "local"


def test_request_context_outside_request():
    assert privacy.request_context() == (None, None)


def test_secret_is_cached_and_warns_once(monkeypatch, caplog):
    monkeypatch.delenv("DK_HASH_SECRET", raising=False)
    monkeypatch.setattr(privacy, "_secret", None)
    with caplog.at_level(logging.WARNING):
        a, b = privacy.secret(), privacy.secret()
    assert a == b
    assert sum("DK_HASH_SECRET" in r.getMessage() for r in caplog.records) == 1


def test_secret_from_env(monkeypatch):
    monkeypatch.setenv("DK_HASH_SECRET", "abc")
    monkeypatch.setattr(privacy, "_secret", None)
    assert privacy.secret() == b"abc"


def test_search_log_has_no_query_text(corpus, caplog):  # noqa: F811
    q = "secret-marker-xyz"
    with caplog.at_level(logging.DEBUG):
        call_tool("search_percona_docs", query=q)
        client = TestClient(server.app)
        client.get("/search", params={"q": q})
        client.post("/search", json={"query": q})
    # Only percona_dk's own records: the test client's httpx logger echoes the URL.
    text = "\n".join(
        r.getMessage() for r in caplog.records if r.name.startswith("percona_dk")
    )
    assert q not in text
    assert text.count("len=17") >= 3


def test_tool_schema_hides_context():
    import asyncio
    from percona_dk import mcp_server

    async def _run():
        async with Client(mcp_server.mcp) as c:
            return {t.name: t.inputSchema for t in await c.list_tools()}
    schemas = asyncio.run(_run())
    assert "ctx" not in schemas["search_percona_docs"]["properties"]
