"""Privacy: client identity, IP handling and log redaction."""

import logging
from datetime import date

import pytest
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
    # Only the test client's own httpx logger is excluded (it echoes the URL).
    text = "\n".join(
        r.getMessage() for r in caplog.records if not r.name.startswith("httpx")
    )
    assert q not in text
    assert text.count("len=17") >= 3


def test_context_param_is_hidden_from_tool_schema():
    import asyncio
    from fastmcp import Context, FastMCP

    probe = FastMCP("probe")

    @probe.tool()
    def echo(text: str, ctx: Context) -> str:
        return text

    async def _run():
        async with Client(probe) as c:
            return {t.name: t.inputSchema for t in await c.list_tools()}
    props = asyncio.run(_run())["echo"]["properties"]
    assert "ctx" not in props and "text" in props


def test_ip_normalisation_is_consistent():
    day = date(2026, 1, 1)
    base = privacy.daily_hash("1.2.3.4", day, b"k")
    for variant in ("1.2.3.4:80", "::ffff:1.2.3.4", " 1.2.3.4 "):
        assert privacy.daily_hash(variant, day, b"k") == base
        assert privacy.truncate_ip(variant) == "1.2.3.0/24"
    assert privacy.truncate_ip("[2001:db8:1::1]:443") == "2001:db8:1::/48"
    assert privacy.daily_hash("[2001:db8:1::1]:443", day, b"k") == \
        privacy.daily_hash("2001:db8:1::1", day, b"k")


def test_invalid_ip_is_never_echoed():
    day = date(2026, 1, 1)
    assert privacy.truncate_ip("garbage") == "invalid"
    assert privacy.daily_hash("garbage", day, b"k") == privacy.daily_hash("invalid", day, b"k")


def test_client_ip_skips_empty_forwarded_entries():
    assert privacy.client_ip({"x-forwarded-for": " , 9.9.9.9"}, "10.0.0.2") == "9.9.9.9"
    assert privacy.client_ip({"x-forwarded-for": " , "}, "10.0.0.2") == "10.0.0.2"


@pytest.mark.parametrize("argv", [
    ["--transport", "sse"], ["--transport", "streamable-http"],
])
def test_mcp_http_transports_disable_access_log(monkeypatch, argv):
    import sys
    import uvicorn
    from percona_dk import mcp_server, version_check

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    monkeypatch.setattr(mcp_server, "_maybe_refresh", lambda: None)
    monkeypatch.setattr(mcp_server, "_warmup", lambda: None)
    monkeypatch.setattr(version_check, "print_version_notice", lambda: None)
    monkeypatch.setattr(sys, "argv", ["percona-dk-mcp", *argv])
    mcp_server.main()
    assert len(calls) == 1 and calls[0]["access_log"] is False


def test_rest_server_disables_access_log(monkeypatch):
    import uvicorn
    from percona_dk import version_check

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    monkeypatch.setattr(version_check, "print_version_notice", lambda: None)
    server.main()
    assert calls[0]["access_log"] is False


def test_client_keys():
    from percona_dk.privacy import client_key, client_keys
    assert client_keys(None, "1.2.3.4", "sess") == ["local"]
    h = {"x-forwarded-for": "203.0.113.7"}
    ip_only = client_keys(h, None, None)
    assert len(ip_only) == 1 and ip_only[0].startswith("ip:")
    both = client_keys(h, None, "sess")
    assert both == [ip_only[0], "s:sess"]
    assert client_key(h, None, "sess") == "s:sess"  # unchanged
    assert client_keys({}, None, None) == ["local"]
