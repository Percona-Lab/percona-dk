"""Aggregated usage metrics for the public endpoint, and the weekly report.

One row per tool or endpoint call goes into DATA_DIR/metrics.db:

- events: when, which tool, a weekly pseudonymous client id (see
  privacy.metrics_client), the client's self-reported name, result count,
  top relevance score, latency, CPU time, query length and top repo.
- queries: raw query text, kept 30 days for search-quality review. This
  is the only place query text is stored.

Events are kept 400 days. Recording never raises: a metrics failure must
not fail a user's call.

`percona-dk-report --days 7 [--json]` prints the report, then purges.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from dotenv import load_dotenv

from percona_dk import shared

log = logging.getLogger(__name__)

DAY_S = 86400.0
QUERY_RETENTION_DAYS = 30
EVENT_RETENTION_DAYS = 400
LOW_SCORE = 0.35
SEARCH_TOOL = "search_percona_docs"
DB_TIMEOUT_S = 1.0  # a busy DB drops the event rather than stall the call
# Ids that don't identify a client: no HTTP request, or no IP.
UNATTRIBUTED = frozenset({"local", "anon"})
# clientInfo.name is free text from the client: keep only short plain names.
_CLIENT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._/()+-]{0,39}")


def _data_dir() -> Path:
    """DATA_DIR resolved the same way as mcp_server.py and server.py."""
    pkg_dir = Path(__file__).resolve().parent.parent.parent
    env_dir = Path.cwd()
    for candidate in (Path.cwd() / ".env", pkg_dir / ".env"):
        if candidate.is_file():
            env_dir = candidate.parent
            load_dotenv(candidate)
            break
    raw = Path(os.getenv("DATA_DIR", "data"))
    return raw.resolve() if raw.is_absolute() else (env_dir / raw).resolve()


_DATA_DIR = _data_dir()
METRICS_DB = _DATA_DIR / "metrics.db"
FEEDBACK_FILE = _DATA_DIR / "feedback.jsonl"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    ts REAL, day TEXT, client TEXT, client_name TEXT, tool TEXT,
    results INTEGER, top_score REAL, latency_ms INTEGER, cpu_ms INTEGER,
    query_len INTEGER, top_repo TEXT
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS queries (ts REAL, text TEXT);
CREATE INDEX IF NOT EXISTS queries_ts ON queries(ts);
"""

_purge_thread: threading.Thread | None = None
_purge_stop = threading.Event()
_purge_lock = threading.Lock()
_ready_dbs: set[str] = set()  # DB paths whose schema this process created
_ready_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    """Open METRICS_DB; on first use in this process create it, mode 0600."""
    path = str(METRICS_DB)
    if path not in _ready_dbs or not os.path.exists(path):
        with _ready_lock:
            # Query text lives here: owner-only. WAL/SHM files inherit it.
            os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
            os.chmod(path, 0o600)
            with closing(sqlite3.connect(path, timeout=DB_TIMEOUT_S)) as setup:
                setup.execute("PRAGMA journal_mode=WAL")
                setup.executescript(_SCHEMA)
            _ready_dbs.add(path)
    return sqlite3.connect(path, timeout=DB_TIMEOUT_S)


def normalize_client_name(name: str | None) -> str | None:
    """A short plain client name, "other" for anything else, None if absent."""
    if not name:
        return None
    return name if _CLIENT_NAME_RE.fullmatch(name) else "other"


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------

def record(tool: str, *, client: str, client_name: str | None, results: int,
           top_score: float | None, latency_ms: int, cpu_ms: int,
           query: str | None, top_repo: str | None,
           now: float | None = None) -> None:
    """Store one call. Never raises; on failure logs a WARNING (no query text)."""
    try:
        ts = time.time() if now is None else now
        day = datetime.fromtimestamp(ts, timezone.utc).date().isoformat()
        client_name = normalize_client_name(client_name)
        METRICS_DB.parent.mkdir(parents=True, exist_ok=True)
        with closing(_connect()) as conn, conn:
            conn.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (ts, day, client, client_name, tool, results, top_score,
                 latency_ms, cpu_ms, None if query is None else len(query), top_repo),
            )
            if query is not None:
                conn.execute("INSERT INTO queries VALUES (?,?)", (ts, query))
    except Exception as exc:  # noqa: BLE001 - metrics must never fail a call
        log.warning("metrics: could not record %s event: %s", tool, type(exc).__name__)


def cpu_timed(fn: Callable, *args, **kwargs) -> tuple[object, int]:
    """Run fn and return (result, CPU ms of this thread).

    Meant to run inside the search pool worker, so the CPU time is the
    search's own and not other requests'.
    """
    start = time.thread_time()
    result = fn(*args, **kwargs)
    return result, int((time.thread_time() - start) * 1000)


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------

def purge(now: float) -> None:
    """Drop queries older than 30 days and events older than 400 days."""
    if not METRICS_DB.exists():
        return
    try:
        with closing(_connect()) as conn, conn:
            conn.execute("DELETE FROM queries WHERE ts < ?",
                         (now - QUERY_RETENTION_DAYS * DAY_S,))
            conn.execute("DELETE FROM events WHERE ts < ?",
                         (now - EVENT_RETENTION_DAYS * DAY_S,))
    except sqlite3.Error as exc:
        log.warning("metrics: purge failed: %s", type(exc).__name__)


def daily_purge() -> None:
    """Everything that expires once a day: metrics rows and old feedback."""
    now = time.time()
    purge(now)
    removed = shared.purge_feedback(FEEDBACK_FILE, datetime.fromtimestamp(now, timezone.utc))
    if removed:
        log.info("Purged %d feedback entries older than %d days",
                 removed, shared.FEEDBACK_RETENTION_DAYS)


def _purge_loop() -> None:
    while not _purge_stop.is_set():
        try:
            daily_purge()
        except Exception:  # noqa: BLE001 - keep the loop alive
            log.exception("metrics: daily purge failed")
        _purge_stop.wait(DAY_S)


def start_purge_thread() -> threading.Thread:
    """Start the daily purge thread once per process; return it."""
    global _purge_thread
    with _purge_lock:
        if _purge_thread is None:
            _purge_thread = threading.Thread(
                target=_purge_loop, name="dk-metrics-purge", daemon=True)
            _purge_thread.start()
        return _purge_thread


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _rate(part: int, whole: int) -> float:
    return round(part / whole, 4) if whole else 0.0


def report(days: int, now: float) -> dict:
    """Aggregates over the last `days` days. A missing DB gives zeros."""
    rows: list[tuple] = []
    if METRICS_DB.exists():
        try:
            with closing(sqlite3.connect(METRICS_DB, timeout=DB_TIMEOUT_S)) as conn:
                rows = conn.execute(
                    "SELECT day, client, client_name, tool, results, top_score,"
                    " cpu_ms, top_repo FROM events WHERE ts >= ? AND ts <= ?",
                    (now - days * DAY_S, now),
                ).fetchall()
        except sqlite3.Error as exc:
            log.warning("metrics: could not read %s: %s", METRICS_DB, type(exc).__name__)
    return _aggregate(rows, days)


def _aggregate(rows: list[tuple], days: int) -> dict:
    days_by_client: dict[str, set[str]] = {}
    name_by_client: dict[str, str] = {}
    searches = zero = low = cpu_ms = unattributed = 0
    tools: Counter = Counter()
    repos: Counter = Counter()
    for day, client, name, tool, results, top_score, cpu, top_repo in rows:
        if client in UNATTRIBUTED:
            unattributed += 1
        else:
            days_by_client.setdefault(client, set()).add(day)
            name_by_client.setdefault(client, name or "unknown")
        tools[tool] += 1
        cpu_ms += cpu or 0
        if top_repo:
            repos[top_repo] += 1
        if tool == SEARCH_TOOL:
            searches += 1
            zero += results == 0
            low += top_score is not None and top_score < LOW_SCORE
    unique = len(days_by_client)
    repeat = sum(1 for d in days_by_client.values() if len(d) >= 2)
    return {
        "days": days,
        "unique_clients": unique,
        "repeat_rate": _rate(repeat, unique),
        "unattributed_calls": unattributed,
        "client_mix": dict(Counter(name_by_client.values()).most_common()),
        "calls_per_tool": dict(tools.most_common()),
        "zero_result_rate": _rate(zero, searches),
        "low_score_rate": _rate(low, searches),
        "top_repos": dict(repos.most_common(20)),
        "cpu_seconds": round(cpu_ms / 1000, 3),
    }


def _pct(x: float) -> str:
    return f"{x * 100:.1f}%"


def _counts(title: str, counts: dict) -> list[str]:
    lines = ["", f"## {title}", ""]
    if not counts:
        return lines + ["(none)"]
    lines += ["| | Count |", "|---|---:|"]
    return lines + [f"| {k} | {v} |" for k, v in counts.items()]


def render_markdown(out: dict) -> str:
    lines = [
        f"# Percona DK usage, last {out['days']} days",
        "",
        f"- Unique clients: {out['unique_clients']}",
        f"- Repeat rate (seen on 2+ days): {_pct(out['repeat_rate'])}",
        f"- Calls with no client id (stdio or no IP): {out['unattributed_calls']}",
        f"- Zero-result searches: {_pct(out['zero_result_rate'])}",
        f"- Low-score searches (results, but top score < {LOW_SCORE}): "
        f"{_pct(out['low_score_rate'])}",
        "",
        "Client ids rotate each ISO week, so over more than 7 days one client"
        " counts once per week it was seen.",
        f"- CPU seconds: {out['cpu_seconds']}",
    ]
    lines += _counts("Client mix", out["client_mix"])
    lines += _counts("Calls per tool", out["calls_per_tool"])
    lines += _counts("Top repos", out["top_repos"])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for percona-dk-report."""
    parser = argparse.ArgumentParser(description="Percona DK usage report")
    parser.add_argument("--days", type=int, default=7, help="Window in days (default 7)")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of Markdown")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be at least 1")
    now = time.time()
    out = report(args.days, now)
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(render_markdown(out), end="")
    purge(now)


if __name__ == "__main__":
    main()
