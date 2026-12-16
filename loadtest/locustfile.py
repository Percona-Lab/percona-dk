"""Load-test scenarios for the public percona-dk endpoint.

Pick one scenario per run by naming its user class:

    locust -f loadtest/locustfile.py --headless -u 50 -r 5 -t 30m \
        --host https://docs-mcp.percona.com SteadyUser

- SteadyUser: steady load, one request per second per user (REST search,
  MCP search, document reads).
- ScraperUser: one client walking /document pages as fast as it can.
- HeavyUser: 500-character queries, top_k=20, version and source filters.
- The spike (0 -> 50 users in 60 s) is loadtest/spike.py, a separate file
  because Locust applies any LoadTestShape it finds to every run.

Settings (environment variables):

- DK_MCP_URL: the MCP endpoint. Default: <host>/mcp.
- DK_LT_SPOOF_IPS: "1" (default) gives each simulated user its own
  CF-Connecting-IP from 198.18.0.0/15 (a benchmarking range), so per-client
  rate limits see separate clients. It only takes effect when the server
  trusts proxy headers (DK_TRUST_PROXY_HEADERS=1, no proxy in front). Behind
  Cloudflare the header is replaced with the real IP, so run the scraper
  from a different machine than the other users.

At the end of a run the pass criteria of the chosen scenario are checked
(see loadtest/README.md); a failed check makes Locust exit with code 1.
"""

from __future__ import annotations

import itertools
import json
import os
import random
import threading
from collections import Counter
from pathlib import Path

from locust import HttpUser, between, constant_throughput, events, tag, task
from locust.stats import StatsEntry

HERE = Path(__file__).resolve().parent
MAX_QUERY_CHARS = 500
MAX_TOP_K = 20
STEADY_P95_MS = 2000
SCRAPER_PREFIX = "scrape "


def _lines(name: str) -> list[str]:
    text = (HERE / name).read_text(encoding="utf-8")
    return [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]


QUERIES: list[tuple[str, str | None]] = [
    (q, v or None) for q, _, v in (ln.partition("\t") for ln in _lines("queries.txt"))
]
PAGES: list[str] = [f"https://docs.percona.com{p}" for p in _lines("pages.txt")]

_ip_counter = itertools.count(1)
_ip_lock = threading.Lock()


def _next_ip() -> str:
    """A distinct address in 198.18.0.0/15 for each simulated user."""
    with _ip_lock:
        n = next(_ip_counter)
    return f"198.{18 + (n >> 16) % 2}.{(n >> 8) & 255}.{n & 255}"


# ---------------------------------------------------------------------------
# Status counting and the pass criteria
# ---------------------------------------------------------------------------

_status: Counter = Counter()  # (request name, "busy" | "429" | "5xx") -> count


def _kind(text: str) -> str | None:
    """"busy" (search pool full) or "429" (rate limit) from an error text."""
    low = (text or "").lower()
    if "busy" in low:
        return "busy"
    if "rate limit" in low or "too many" in low:
        return "429"
    return None


@events.request.add_listener
def _count(name, response=None, exception=None, **_kw):
    code = getattr(response, "status_code", 0) or 0
    if code >= 500 or (exception is not None and code == 0):
        _status[(name, "5xx")] += 1


def _count_where(kind: str, scraper: bool | None = None) -> int:
    return sum(n for (name, k), n in _status.items() if k == kind and (
        scraper is None or name.startswith(SCRAPER_PREFIX) == scraper))


def check_criteria(classes: set[str], *, p95_ms: float, requests: int,
                   failures: int, exceptions: int) -> list[str]:
    """Failed pass criteria for a run of the given user classes.

    `failures` counts every failed request: the scraper's 404s and 429s are
    marked as successes, so any failure, by anyone, fails the run.
    """
    out = []
    if not requests:
        out.append("no requests were made (wrong class name, or the host is unreachable)")
    if exceptions:
        out.append(f"{exceptions} uncaught exceptions in tasks or handlers (see the log)")
    if failures:
        out.append(f"{failures} requests failed (want 0; see the error report)")
    busy = _count_where("busy")
    if busy:
        out.append(f"of which {busy} were refused as busy (search pool full): "
                   "raise DK_MAX_CONCURRENT or use fewer users")
    others_429 = _count_where("429", scraper=False)
    if others_429:
        out.append(f"of which {others_429} were rate limits on users other than the scraper")
    errors = _count_where("5xx")
    if errors:
        out.append(f"{errors} responses were 5xx or connection errors (want 0)")
    if classes & {"SteadyUser", "SpikeUser"} and p95_ms >= STEADY_P95_MS:
        out.append(f"p95 is {p95_ms:.0f} ms (want < {STEADY_P95_MS} ms)")
    if "ScraperUser" in classes and not _count_where("429", scraper=True):
        out.append("the scraper never got a 429 (rate limit not reached)")
    return out


def _p95_without_scraper(stats) -> float:
    """p95 of every request except the scraper's: the other users' latency."""
    others = StatsEntry(stats, "others", None, use_response_times_cache=False)
    for (name, _method), entry in stats.entries.items():
        if not name.startswith(SCRAPER_PREFIX):
            others.extend(entry)
    return others.get_response_time_percentile(0.95) or 0


@events.quitting.add_listener
def _verdict(environment, **_kw):
    classes = {cls.__name__ for cls in (environment.user_classes or [])}
    stats = environment.stats
    p95 = _p95_without_scraper(stats)
    runner = environment.runner
    exceptions = len(getattr(runner, "exceptions", {}) or {})
    failures = check_criteria(classes, p95_ms=p95, requests=stats.total.num_requests,
                              failures=stats.total.num_failures, exceptions=exceptions)
    for line in failures:
        print(f"FAIL: {line}")
    # Set explicitly: Locust's default would fail a scraper run on its own
    # 429s; the checks above already cover failures and exceptions.
    environment.process_exit_code = 1 if failures else 0
    if not failures:
        print(f"PASS: {', '.join(sorted(classes))} (achieved {stats.total.total_rps:.1f} req/s; "
              f"p95 without the scraper {p95:.0f} ms; "
              f"429s: scraper {_count_where('429', scraper=True)}, "
              f"others {_count_where('429', scraper=False)})")


# ---------------------------------------------------------------------------
# Clients
# ---------------------------------------------------------------------------

class DKUser(HttpUser):
    """Base class: REST search and documents, plus MCP tools/call."""

    abstract = True

    def on_start(self) -> None:
        if os.environ.get("DK_LT_SPOOF_IPS", "1") == "1":
            self.client.headers["CF-Connecting-IP"] = _next_ip()
        self.mcp_url = os.environ.get("DK_MCP_URL") or f"{self.host.rstrip('/')}/mcp"
        self._reset_mcp()
        self.rpc_id = 0

    def _reset_mcp(self) -> None:
        self.mcp_session: str | None = None
        self.mcp_protocol: str | None = None
        self.mcp_ready = False  # initialized, with or without a session id

    # REST ------------------------------------------------------------------

    def rest_search(self, query: str, version: str | None, *, top_k: int = 5,
                    source: str | None = None, name: str = "GET /search") -> None:
        params = {"q": query, "top_k": top_k}
        if version:
            params["version"] = version
        if source:
            params["source"] = source
        # Any 200 counts, including "No results found" (a query for a
        # product or version this index doesn't hold).
        with self.client.get("/search", params=params, name=name,
                             catch_response=True) as r:
            _label_429(r, name)

    def rest_document(self, url: str, name: str = "GET /document") -> None:
        with self.client.get("/document", params={"url": url}, name=name,
                             catch_response=True) as r:
            if r.status_code == 404:
                r.success()  # page not in this index: fine for load purposes
            else:
                _label_429(r, name)

    # MCP (streamable HTTP, JSON-RPC) ---------------------------------------

    def _rpc(self, method: str, params: dict | None, name: str,
             notify: bool = False) -> dict | None:
        """One JSON-RPC call; marks the request failed and returns None on error."""
        headers = {"Accept": "application/json, text/event-stream",
                   "Content-Type": "application/json"}
        if self.mcp_session:
            headers["Mcp-Session-Id"] = self.mcp_session
        if self.mcp_protocol:
            headers["MCP-Protocol-Version"] = self.mcp_protocol
        body: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        if not notify:
            self.rpc_id += 1
            body["id"] = self.rpc_id
        with self.client.post(self.mcp_url, data=json.dumps(body), headers=headers,
                              name=name, catch_response=True) as r:
            if r.status_code == 404 and self.mcp_session:
                self._reset_mcp()  # session expired or server restarted
                r.failure("HTTP 404: MCP session lost, re-initializing")
                return None
            if r.status_code >= 400:
                if r.status_code == 429:
                    _label_429(r, name)
                else:
                    r.failure(f"HTTP {r.status_code}")
                return None
            if "mcp-session-id" in r.headers:
                self.mcp_session = r.headers["mcp-session-id"]
            if notify:
                return None
            msg = _parse_rpc(r, body["id"])
            if msg is None or "error" in msg or not isinstance(msg.get("result"), dict):
                r.failure(f"bad JSON-RPC reply: {str(msg)[:200]}")
                return None
            result = msg["result"]
            error = _tool_error(result) if method == "tools/call" else None
            if error:
                # Rate limits, busy and timeouts come back as a tool result
                # whose text starts with "Error:", not as HTTP errors.
                kind = _kind(error)
                if kind:
                    _status[(name, kind)] += 1
                r.failure(f"tool error ({kind or 'other'}): {error[:120]}")
                return None
            return result

    def mcp_call(self, tool: str, arguments: dict) -> None:
        if not self.mcp_ready:
            init = self._rpc("initialize", {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "dk-loadtest", "version": "1"},
            }, name="MCP initialize")
            if init is None:
                return
            self.mcp_protocol = init.get("protocolVersion") or "2025-06-18"
            self._rpc("notifications/initialized", None, name="MCP initialized",
                      notify=True)
            self.mcp_ready = True
        self._rpc("tools/call", {"name": tool, "arguments": arguments}, name=f"MCP {tool}")


def _tool_error(result: dict) -> str | None:
    """The error text of a tools/call result, or None if it succeeded."""
    texts = [c.get("text", "") for c in result.get("content", []) or []
             if isinstance(c, dict) and c.get("type") == "text"]
    first = texts[0] if texts else ""
    if result.get("isError") or first.startswith("Error:"):
        return first or "tool returned isError"
    return None


def _label_429(r, name: str) -> None:
    """Fail a 429 and say which it is: the search pool was full, or a rate limit."""
    if r.status_code != 429:
        return
    kind = _kind(r.text) or "429"
    _status[(name, kind)] += 1
    if kind == "busy":
        r.failure("429 server busy: search pool full (raise DK_MAX_CONCURRENT or add capacity)")
    else:
        r.failure("429 rate limited")


def _parse_rpc(response, request_id: int) -> dict | None:
    """The JSON-RPC reply to `request_id`, from a JSON or text/event-stream body.

    An event stream may carry notifications or empty priming events before
    the reply; data lines of one event are joined.
    """
    ctype = response.headers.get("content-type", "")
    try:
        if "text/event-stream" not in ctype:
            msg = response.json()
            return msg if isinstance(msg, dict) else None
        for event in response.text.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(ln[5:].lstrip() for ln in event.split("\n")
                             if ln.startswith("data:"))
            if not data.strip():
                continue
            msg = json.loads(data)
            if isinstance(msg, dict) and msg.get("id") == request_id:
                return msg
        return None
    except ValueError:
        return None


class SteadyUser(DKUser):
    """Scenario 1: steady mixed traffic, one request per second per user."""

    wait_time = constant_throughput(1)

    @tag("rest")
    @task(5)
    def search(self) -> None:
        self.rest_search(*random.choice(QUERIES))

    @tag("mcp")
    @task(3)
    def mcp_search(self) -> None:
        query, version = random.choice(QUERIES)
        args = {"query": query, "top_k": 5}
        if version:
            args["version"] = version
        self.mcp_call("search_percona_docs", args)

    @tag("rest")
    @task(2)
    def document(self) -> None:
        self.rest_document(random.choice(PAGES))


class ScraperUser(DKUser):
    """Scenario 3: one client walking every page with no pause.

    Run it with -u 1 next to SteadyUser (two classes on the command line)
    to check that only the scraper is limited.
    """

    wait_time = between(0, 0)
    fixed_count = 1

    def on_start(self) -> None:
        super().on_start()
        self.pages = itertools.cycle(PAGES)

    @task
    def walk(self) -> None:
        url = next(self.pages)
        with self.client.get("/document", params={"url": url},
                             name=f"{SCRAPER_PREFIX}GET /document",
                             catch_response=True) as r:
            if r.status_code == 429:
                _status[(f"{SCRAPER_PREFIX}GET /document", "429")] += 1
                r.success()  # expected: the limit doing its job
            elif r.status_code == 404:
                r.success()  # page not in this index


class HeavyUser(DKUser):
    """Scenario 4: the most expensive requests the limits allow."""

    wait_time = constant_throughput(1)

    @task
    def heavy_search(self) -> None:
        query, version = random.choice(QUERIES)
        while len(query) < MAX_QUERY_CHARS:
            query += " " + random.choice(QUERIES)[0]
        self.rest_search(query[:MAX_QUERY_CHARS], version or "8.4", top_k=MAX_TOP_K,
                         source="all", name="GET /search heavy")
