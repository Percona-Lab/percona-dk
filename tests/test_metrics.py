"""Usage metrics: metrics.db, the weekly report and recording from the tools."""

import json
import logging
import sqlite3
import threading
from datetime import date, datetime, timezone

from fastapi.testclient import TestClient

from percona_dk import mcp_server, metrics, privacy, server
from test_agent_tools import call_tool, corpus  # noqa: F401  (fixture)

DAY = 86400.0
NOW = 1_800_000_000.0  # a fixed "now" for report and purge tests


def _event(ts: float, client: str, *, tool: str = "search_percona_docs",
           client_name: str | None = "claude-code", results: int = 3,
           top_score: float | None = 0.8, query: str | None = "q",
           top_repo: str | None = "percona/pxb-docs", cpu_ms: int = 5) -> None:
    metrics.record(tool, client=client, client_name=client_name, results=results,
                   top_score=top_score, latency_ms=10, cpu_ms=cpu_ms, query=query,
                   top_repo=top_repo, now=ts)


def _rows(sql: str) -> list[tuple]:
    with sqlite3.connect(metrics.METRICS_DB) as conn:
        return conn.execute(sql).fetchall()


def test_metrics_db_is_isolated_in_tests(tmp_path_factory):
    assert str(metrics.METRICS_DB).startswith(str(tmp_path_factory.getbasetemp()))


def test_report_unique_and_repeat():
    _event(NOW - 5 * DAY, "w:a")
    _event(NOW - 3 * DAY, "w:a")
    _event(NOW - 4 * DAY, "w:b")
    out = metrics.report(7, NOW)
    assert out["unique_clients"] == 2
    assert out["repeat_rate"] == 0.5


def test_report_window_excludes_old_events():
    _event(NOW - 10 * DAY, "w:old")
    _event(NOW - 1 * DAY, "w:new")
    assert metrics.report(7, NOW)["unique_clients"] == 1


def test_zero_and_low_score_rates():
    _event(NOW - DAY, "w:a", results=0, top_score=None, top_repo=None)
    _event(NOW - DAY, "w:a", results=3, top_score=0.2)
    _event(NOW - DAY, "w:a", results=3, top_score=0.9)
    _event(NOW - DAY, "w:a", results=5, top_score=0.6)
    # Non-search calls do not count towards search rates.
    _event(NOW - DAY, "w:a", tool="get_percona_doc", results=0, top_score=None,
           query=None, top_repo=None)
    out = metrics.report(7, NOW)
    assert out["zero_result_rate"] == 0.25
    assert out["low_score_rate"] == 0.25
    assert out["calls_per_tool"] == {"search_percona_docs": 4, "get_percona_doc": 1}
    assert out["top_repos"] == {"percona/pxb-docs": 3}


def test_report_cpu_and_client_mix():
    _event(NOW - DAY, "w:a", client_name="cursor", cpu_ms=1500)
    _event(NOW - DAY, "w:a", client_name="cursor", cpu_ms=500)
    _event(NOW - DAY, "rest-x", client_name="rest", cpu_ms=0)
    out = metrics.report(7, NOW)
    assert out["cpu_seconds"] == 2.0
    assert out["client_mix"] == {"cursor": 1, "rest": 1}


def test_report_on_missing_db_is_empty_and_creates_nothing():
    out = metrics.report(7, NOW)
    assert out["unique_clients"] == 0 and out["repeat_rate"] == 0.0
    assert out["zero_result_rate"] == 0.0
    assert not metrics.METRICS_DB.exists()


def test_purge_drops_old_queries_keeps_events():
    _event(NOW - 31 * DAY, "w:a", query="old secret question")
    _event(NOW - DAY, "w:a", query="recent question")
    _event(NOW - 401 * DAY, "w:a", query=None)
    metrics.purge(NOW)
    assert [r[0] for r in _rows("SELECT text FROM queries")] == ["recent question"]
    days = sorted(r[0] for r in _rows("SELECT ts FROM events"))
    assert days == [NOW - 31 * DAY, NOW - DAY]


def test_purge_without_db_creates_nothing():
    metrics.purge(NOW)
    assert not metrics.METRICS_DB.exists()


def test_record_never_raises(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(metrics, "METRICS_DB", tmp_path)  # a directory
    with caplog.at_level(logging.WARNING, logger="percona_dk.metrics"):
        assert _event(NOW, "w:a", query="do not log me") is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings
    assert all("do not log me" not in r.getMessage() for r in caplog.records)


def test_record_without_client_info():
    _event(NOW - DAY, "w:a", client_name=None)
    assert _rows("SELECT client_name FROM events") == [(None,)]
    assert metrics.report(7, NOW)["client_mix"] == {"unknown": 1}


def test_record_stores_query_only_in_queries_table():
    _event(NOW - DAY, "w:a", query="how to bootstrap pxc")
    assert _rows("SELECT text FROM queries") == [("how to bootstrap pxc",)]
    assert _rows("SELECT query_len FROM events") == [(len("how to bootstrap pxc"),)]


def test_mcp_search_records_event(corpus):  # noqa: F811
    call_tool("search_percona_docs", query="xtrabackup backup overview", top_k=3)
    rows = _rows("SELECT tool, client, results, top_score, top_repo, query_len FROM events")
    assert len(rows) == 1
    tool, client, results, top_score, top_repo, query_len = rows[0]
    assert tool == "search_percona_docs"
    assert client == "local"  # in-memory client: no HTTP request
    assert results >= 1 and 0.0 <= top_score <= 1.0
    assert top_repo.startswith("percona")
    assert query_len == len("xtrabackup backup overview")
    assert _rows("SELECT text FROM queries") == [("xtrabackup backup overview",)]


def test_mcp_records_client_name(corpus):  # noqa: F811
    call_tool("search_percona_docs", query="xtrabackup", top_k=1)
    # fastmcp's in-memory Client announces itself in clientInfo.
    (name,) = _rows("SELECT client_name FROM events")[0]
    assert name and isinstance(name, str)


def test_mcp_other_tools_record_events(corpus):  # noqa: F811
    call_tool("get_percona_doc", url="https://docs.percona.com/percona-xtrabackup/8.4/backup-overview.html")
    call_tool("list_versions", product="nonexistent-product")
    call_tool("give_feedback", message="broken link", category="documentation")
    rows = _rows("SELECT tool, results, top_score FROM events ORDER BY ts")
    assert [r[0] for r in rows] == ["get_percona_doc", "list_versions", "give_feedback"]
    assert rows[0][1] == 1 and rows[1][1] == 0 and rows[2][1] == 1
    assert all(r[2] is None for r in rows)
    assert _rows("SELECT COUNT(*) FROM queries") == [(0,)]


def test_rate_limited_call_is_not_recorded(corpus, monkeypatch):  # noqa: F811
    class Deny:
        def allow_all(self, keys):
            return False
    monkeypatch.setattr(mcp_server.ratelimit, "search_limiter", lambda: Deny())
    call_tool("search_percona_docs", query="xtrabackup", top_k=1)
    assert not metrics.METRICS_DB.exists()


def test_rest_endpoints_record_events(corpus):  # noqa: F811
    c = TestClient(server.app)
    assert c.get("/search", params={"q": "xtrabackup backup", "top_k": 2}).status_code == 200
    assert c.post("/search", json={"query": "pxc node join", "top_k": 2}).status_code == 200
    assert c.get("/document", params={
        "url": "https://docs.percona.com/percona-xtrabackup/8.4/backup-overview.html"}).status_code == 200
    assert c.get("/document/pxb-docs/docs/backup-overview.md",
                 params={"version": "8.0"}).status_code == 200
    assert c.get("/document/pxb-docs/docs/missing.md",
                 params={"version": "8.0"}).status_code == 404
    assert c.post("/feedback", json={"message": "x", "category": "other"}).status_code == 200
    rows = _rows("SELECT tool, client_name, client, results FROM events ORDER BY ts")
    assert [r[0] for r in rows] == ["search_percona_docs", "search_percona_docs",
                                    "get_percona_doc", "get_percona_doc",
                                    "get_percona_doc", "give_feedback"]
    assert {r[1] for r in rows} == {"rest"}
    # TestClient's peer is "testclient": not an IP, but still hashed, never stored raw.
    assert all(r[2].startswith("w:") for r in rows)
    assert rows[4][3] == 0
    assert len(_rows("SELECT text FROM queries")) == 2


def test_report_cli_json(capsys):
    _event(NOW - DAY, "w:a")
    metrics.main(["--days", "7", "--json"])
    out = json.loads(capsys.readouterr().out)
    for key in ("unique_clients", "repeat_rate", "client_mix", "calls_per_tool",
                "zero_result_rate", "low_score_rate", "top_repos", "cpu_seconds"):
        assert key in out


def test_report_cli_markdown(capsys):
    metrics.main(["--days", "7"])
    out = capsys.readouterr().out
    assert out.startswith("# ") and "Unique clients" in out


def test_daily_purge_calls_purge(monkeypatch):
    calls = []
    monkeypatch.setattr(metrics, "purge", lambda now: calls.append(now))
    metrics.daily_purge()
    assert len(calls) == 1


def test_start_purge_thread_is_idempotent(monkeypatch):
    ran = threading.Event()
    monkeypatch.setattr(metrics, "_purge_thread", None)
    monkeypatch.setattr(metrics, "_purge_stop", threading.Event())
    monkeypatch.setattr(metrics, "daily_purge", ran.set)
    before = threading.active_count()
    t1 = metrics.start_purge_thread()
    t2 = metrics.start_purge_thread()
    assert t1 is t2 and t1.daemon
    assert threading.active_count() == before + 1
    assert ran.wait(5)
    metrics._purge_stop.set()
    t1.join(5)
    assert not t1.is_alive()


def test_mcp_main_starts_purge_only_for_http(monkeypatch):
    import sys
    import uvicorn
    from percona_dk import version_check

    started = []
    monkeypatch.setattr(metrics, "start_purge_thread", lambda: started.append(1))
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    monkeypatch.setattr(mcp_server.mcp, "run", lambda *a, **kw: None)
    monkeypatch.setattr(mcp_server, "_maybe_refresh", lambda: None)
    monkeypatch.setattr(mcp_server, "_warmup", lambda: None)
    monkeypatch.setattr(version_check, "print_version_notice", lambda: None)
    monkeypatch.setattr(sys, "argv", ["percona-dk-mcp"])
    mcp_server.main()
    assert started == []
    monkeypatch.setattr(sys, "argv", ["percona-dk-mcp", "--transport", "streamable-http"])
    mcp_server.main()
    monkeypatch.setattr(sys, "argv", ["percona-dk-mcp", "--transport", "sse"])
    mcp_server.main()
    assert started == [1, 1]


def test_rest_startup_starts_purge(monkeypatch):
    started = []
    monkeypatch.setattr(metrics, "start_purge_thread", lambda: started.append(1))
    monkeypatch.setattr(server, "_warmup", lambda: None)
    server._on_startup()
    assert started == [1]


# ---------------------------------------------------------------------------
# metrics_client: weekly keyed hash of the truncated IP
# ---------------------------------------------------------------------------

def test_metrics_client_local_and_anon():
    assert privacy.metrics_client(None, None) == "local"
    assert privacy.metrics_client({}, None) == "anon"


def test_metrics_client_same_subnet_same_week():
    mon, sun = date(2026, 12, 14), date(2026, 12, 20)
    a = privacy.metrics_client({}, "203.0.113.5", today=mon)
    b = privacy.metrics_client({}, "203.0.113.77", today=sun)
    assert a == b and a.startswith("w:") and len(a) == 2 + 16
    assert "203.0.113" not in a


def test_metrics_client_changes_with_week_and_subnet():
    week1, week2 = date(2026, 12, 14), date(2026, 12, 21)
    a = privacy.metrics_client({}, "203.0.113.5", today=week1)
    assert a != privacy.metrics_client({}, "203.0.113.5", today=week2)
    assert a != privacy.metrics_client({}, "198.51.100.5", today=week1)


def test_metrics_client_defaults_to_today():
    today = datetime.now(timezone.utc).date()
    assert privacy.metrics_client({}, "203.0.113.5") == privacy.metrics_client(
        {}, "203.0.113.5", today=today)


# ---------------------------------------------------------------------------
# Review follow-ups
# ---------------------------------------------------------------------------

def test_client_name_is_normalised():
    _event(NOW - DAY, "w:a", client_name="claude-code")
    _event(NOW - DAY, "w:b", client_name="x | y\n## heading")
    _event(NOW - DAY, "w:c", client_name="n" * 500)
    names = sorted(r[0] for r in _rows("SELECT client_name FROM events"))
    assert names == ["claude-code", "other", "other"]


def test_local_and_anon_are_not_counted_as_clients():
    _event(NOW - 2 * DAY, "local")
    _event(NOW - DAY, "local")
    _event(NOW - DAY, "anon")
    _event(NOW - DAY, "w:a")
    out = metrics.report(7, NOW)
    assert out["unique_clients"] == 1 and out["repeat_rate"] == 0.0
    assert out["unattributed_calls"] == 3
    assert sum(out["calls_per_tool"].values()) == 4


def test_metrics_failure_never_breaks_a_tool_call(corpus, monkeypatch):  # noqa: F811
    def boom(*a, **kw):
        raise RuntimeError("metrics broke")
    monkeypatch.setattr(mcp_server, "metrics_client", boom)
    out = call_tool("search_percona_docs", query="xtrabackup backup overview", top_k=1)
    assert "xtrabackup" in out.lower()


def test_rest_metrics_failure_never_breaks_a_request(corpus, monkeypatch):  # noqa: F811
    def boom(*a, **kw):
        raise RuntimeError("metrics broke")
    monkeypatch.setattr(server, "metrics_client", boom)
    c = TestClient(server.app)
    assert c.get("/search", params={"q": "xtrabackup", "top_k": 1}).status_code == 200


def test_metrics_db_is_private():
    _event(NOW - DAY, "w:a")
    assert metrics.METRICS_DB.stat().st_mode & 0o777 == 0o600


def test_report_on_unreadable_db_is_empty(tmp_path, monkeypatch):
    bad = tmp_path / "metrics.db"
    bad.write_bytes(b"not a database" * 100)
    monkeypatch.setattr(metrics, "METRICS_DB", bad)
    assert metrics.report(7, NOW)["unique_clients"] == 0
