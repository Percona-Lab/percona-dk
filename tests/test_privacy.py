"""Privacy: client identity, IP handling and log redaction."""

import logging
from datetime import date

import pytest
from fastapi.testclient import TestClient
from fastmcp import Client

from percona_dk import privacy, server
from test_agent_tools import call_tool, corpus  # noqa: F401  (fixture)


def test_client_ip_prefers_cf_connecting_ip(monkeypatch):
    monkeypatch.setenv("DK_TRUST_PROXY_HEADERS", "1")
    headers = {"cf-connecting-ip": "198.51.100.7", "x-forwarded-for": "10.0.0.1"}
    assert privacy.client_ip(headers, "10.0.0.2") == "198.51.100.7"


def test_client_ip_falls_back_to_forwarded_then_peer(monkeypatch):
    monkeypatch.setenv("DK_TRUST_PROXY_HEADERS", "1")
    assert privacy.client_ip({"x-forwarded-for": "10.0.0.1, 10.0.0.9"}, "10.0.0.2") == "10.0.0.9"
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


def test_client_key_variants(monkeypatch):
    monkeypatch.setenv("DK_TRUST_PROXY_HEADERS", "1")
    h = {"cf-connecting-ip": "198.51.100.7"}
    assert privacy.client_key(h, None, "abc") == "s:abc"
    assert privacy.client_key(h, None, None).startswith("ip:")
    assert privacy.client_key({}, None, None) == "anon"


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


def test_client_ip_skips_empty_forwarded_entries(monkeypatch):
    monkeypatch.setenv("DK_TRUST_PROXY_HEADERS", "1")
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
    assert calls[0]["timeout_graceful_shutdown"] == 2


def test_rest_server_disables_access_log(monkeypatch):
    import sys
    import uvicorn
    from percona_dk import version_check

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    monkeypatch.setattr(version_check, "print_version_notice", lambda: None)
    monkeypatch.setattr(sys, "argv", ["percona-dk-server"])
    server.main()
    assert calls[0]["access_log"] is False


def test_client_keys(monkeypatch):
    monkeypatch.setenv("DK_TRUST_PROXY_HEADERS", "1")
    from percona_dk.privacy import client_key, client_keys
    assert client_keys(None, "1.2.3.4", "sess") == ["local"]
    h = {"x-forwarded-for": "203.0.113.7"}
    ip_only = client_keys(h, None, None)
    assert len(ip_only) == 1 and ip_only[0].startswith("ip:")
    both = client_keys(h, None, "sess")
    assert both == [ip_only[0], "s:sess"]
    assert client_key(h, None, "sess") == "s:sess"  # unchanged
    assert client_keys({}, None, None) == ["anon"]


# --- final-review fixes -------------------------------------------------------

def test_forwarded_headers_ignored_by_default(monkeypatch):
    monkeypatch.delenv("DK_TRUST_PROXY_HEADERS", raising=False)
    h = {"cf-connecting-ip": "198.51.100.7", "x-forwarded-for": "6.6.6.6"}
    assert privacy.client_ip(h, "10.0.0.2") == "10.0.0.2"
    spoofed = privacy.client_keys(h, "10.0.0.2", None)
    assert spoofed == privacy.client_keys({}, "10.0.0.2", None)


def test_trusted_proxy_uses_cf_connecting_ip(monkeypatch):
    monkeypatch.setenv("DK_TRUST_PROXY_HEADERS", "1")
    h = {"cf-connecting-ip": "198.51.100.7", "x-forwarded-for": "6.6.6.6"}
    assert privacy.client_ip(h, "10.0.0.2") == "198.51.100.7"


def test_trusted_proxy_uses_rightmost_forwarded_entry(monkeypatch):
    monkeypatch.setenv("DK_TRUST_PROXY_HEADERS", "1")
    h = {"x-forwarded-for": "6.6.6.6, 203.0.113.9"}
    assert privacy.client_ip(h, "10.0.0.2") == "203.0.113.9"
    assert privacy.client_ip({"x-forwarded-for": "6.6.6.6, 203.0.113.9 , "},
                             "10.0.0.2") == "203.0.113.9"
    assert privacy.client_ip({}, "10.0.0.2") == "10.0.0.2"


def test_http_request_without_identity_is_anon_not_local():
    assert privacy.client_keys({}, None, None) == ["anon"]
    assert privacy.client_key({}, None, None) == "anon"
    assert privacy.client_keys(None, None, None) == ["local"]


def test_rest_server_host_and_port_configurable(monkeypatch):
    import sys
    import uvicorn
    from percona_dk import version_check

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    monkeypatch.setattr(version_check, "print_version_notice", lambda: None)
    monkeypatch.setattr(sys, "argv", ["percona-dk-server"])
    server.main()
    monkeypatch.setattr(sys, "argv", ["percona-dk-server", "--host", "127.0.0.1",
                                      "--port", "9001"])
    server.main()
    assert (calls[0]["host"], calls[0]["port"]) == ("0.0.0.0", 8000)
    assert (calls[1]["host"], calls[1]["port"]) == ("127.0.0.1", 9001)


@pytest.fixture
def fastmcp_caplog(caplog):
    """caplog that also sees the fastmcp loggers (they do not propagate)."""
    fm = logging.getLogger("fastmcp")
    fm.addHandler(caplog.handler)
    caplog.set_level(logging.DEBUG)
    yield caplog
    fm.removeHandler(caplog.handler)


def test_invalid_tool_arguments_are_not_logged(fastmcp_caplog):
    import asyncio
    from percona_dk import mcp_server

    async def _run():
        async with Client(mcp_server.mcp) as c:
            for name, args in [
                ("search_percona_docs", {"q": "SECRETQ1"}),
                ("search_percona_docs", {"query": "SECRETQ2", "top_k": "many"}),
                ("give_feedback", {"message": "SECRETF1", "category": "bogus"}),
            ]:
                with pytest.raises(Exception):
                    await c.call_tool(name, args)
    asyncio.run(_run())
    text = "\n".join(r.getMessage() for r in fastmcp_caplog.records)
    for secret in ("SECRETQ1", "SECRETQ2", "SECRETF1"):
        assert secret not in text
    invalid = [r.getMessage() for r in fastmcp_caplog.records
               if r.getMessage().startswith("Invalid arguments for tool")]
    assert any("search_percona_docs" in m for m in invalid)
    assert any("give_feedback" in m for m in invalid)


def test_redactor_withholds_unstructured_detail():
    f = privacy.ToolArgRedactor()
    r = logging.LogRecord("fastmcp.x", logging.WARNING, __file__, 1,
                          "Invalid arguments for tool %r: %s", ("t", "q=SECRET"), None)
    assert f.filter(r) is True
    assert "SECRET" not in r.getMessage() and "'t'" in r.getMessage()
    pre = logging.LogRecord("fastmcp.x", logging.WARNING, __file__, 1,
                            "Invalid arguments for tool 't': SECRET", None, None)
    f.filter(pre)
    assert "SECRET" not in pre.getMessage()


def test_url_lookup_failure_logs_length_not_url(corpus, caplog, monkeypatch):  # noqa: F811
    from percona_dk import mcp_server

    def boom(*_a, **_k):
        raise RuntimeError("lookup broke")

    monkeypatch.setattr(mcp_server, "resolve_page_url", boom)
    monkeypatch.setattr(server, "resolve_page_url", boom)
    url = "https://docs.percona.com/SECRETURL1/x.html"
    with caplog.at_level(logging.DEBUG):
        call_tool("get_percona_doc", url=url)
        TestClient(server.app).get("/document", params={"url": url})
    text = "\n".join(r.getMessage() for r in caplog.records
                     if not r.name.startswith("httpx"))
    assert "SECRETURL1" not in text
    assert text.count(f"len={len(url)}") >= 2


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record) -> None:
        self.messages.append(record.getMessage())


@pytest.mark.parametrize("parent,child", [
    ("", "lazyroot.new.logger"),          # handler on root
    ("fastmcp", "fastmcp.lazy.new"),      # handler on the fastmcp logger
])
def test_redaction_covers_loggers_created_after_install(parent, child):
    handler = _ListHandler()
    owner = logging.getLogger(parent) if parent else logging.getLogger()
    owner.addHandler(handler)
    try:
        privacy.install_tool_arg_redaction()
        privacy.install_tool_arg_redaction()  # idempotent
        assert handler.filters.count(privacy._redactor) == 1
        lg = logging.getLogger(child)
        lg.setLevel(logging.WARNING)
        lg.warning("Invalid arguments for tool %r: %s", "t",
                   [{"type": "string_type", "loc": ("query",), "input": "SECRETX"}])
    finally:
        owner.removeHandler(handler)
    assert handler.messages
    assert all("SECRETX" not in m for m in handler.messages)
    assert "string_type at query" in handler.messages[-1]


def test_url_lookup_error_text_and_traceback_not_logged(corpus, caplog, monkeypatch):  # noqa: F811
    from percona_dk import mcp_server

    url = "https://docs.percona.com/SECRETURL2/x.html"

    def boom(*_a, **_k):
        raise RuntimeError(f"cannot resolve {url}")

    monkeypatch.setattr(mcp_server, "resolve_page_url", boom)
    monkeypatch.setattr(server, "resolve_page_url", boom)
    with caplog.at_level(logging.DEBUG):
        call_tool("get_percona_doc", url=url)
        TestClient(server.app).get("/document", params={"url": url})
    ours = [r for r in caplog.records if not r.name.startswith("httpx")]
    # The test client's own httpx logger echoes the URL; ignore only that.
    text = "\n".join(caplog.handler.format(r) for r in ours)
    assert "SECRETURL2" not in text
    failed = [r for r in ours if "URL resolution failed" in r.getMessage()]
    assert len(failed) == 2
    assert all(r.exc_info is None and "RuntimeError" in r.getMessage() for r in failed)
