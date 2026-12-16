"""Client identity, IP handling and log redaction.

Full IP addresses and query text must never reach the logs. Rate limits and
metrics identify a client by an MCP session id or a per-day keyed hash of
its IP. The hash is pseudonymous, not anonymous: anyone holding
DK_HASH_SECRET can recompute it for a known IP. Without the secret it cannot
be reversed or linked across days, because the day is part of the input.

Usage metrics use a different id (metrics_client): a keyed hash of the ISO
week and the truncated IP (/24 IPv4, /48 IPv6). A daily hash could not show
repeat use on 2+ days within a week; a weekly hash of a truncated address
can, and still never stores a full IP or links clients across weeks.

Forwarded client-IP headers (CF-Connecting-IP, X-Forwarded-For) are only
trusted when DK_TRUST_PROXY_HEADERS is set; otherwise anyone could spoof
them and pick their own rate-limit key.
"""

import hashlib
import hmac
import ipaddress
import logging
import os
import secrets
from collections.abc import Mapping
from datetime import date, datetime, timezone

log = logging.getLogger(__name__)

_KEPT_HEADERS = ("user-agent", "mcp-protocol-version", "content-length")

LOCAL_KEY = "local"  # no HTTP request at all (stdio, in-memory client)
ANON_KEY = "anon"    # HTTP request with no IP and no session: one shared bucket

_TRUE = {"1", "true", "yes", "on"}

_secret: bytes | None = None


def trust_proxy_headers() -> bool:
    """DK_TRUST_PROXY_HEADERS, read at call time (default off)."""
    return os.environ.get("DK_TRUST_PROXY_HEADERS", "").strip().lower() in _TRUE


def client_ip(headers: Mapping[str, str], peer: str | None) -> str | None:
    """Client IP for keys and logs.

    Untrusted (default): the socket peer only. Trusted: cf-connecting-ip,
    else the right-most non-empty x-forwarded-for entry (the one our own
    proxy appended), else the peer.
    """
    if trust_proxy_headers():
        cf = (headers.get("cf-connecting-ip") or "").strip()
        if cf:
            return cf
        entries = [e.strip() for e in (headers.get("x-forwarded-for") or "").split(",")]
        entries = [e for e in entries if e]
        if entries:
            return entries[-1]
    return peer or None


def normalize_ip(raw: str) -> str:
    """Canonical IP text: no port or brackets, IPv4-mapped IPv6 as IPv4.

    Unparseable input becomes "invalid" so raw text is never hashed or logged.
    """
    text = raw.strip()
    if text.startswith("["):
        text = text[1:].split("]", 1)[0]
    elif text.count(":") == 1:  # host:port; a bare IPv6 has several colons
        text = text.split(":", 1)[0]
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return "invalid"
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return str(addr)


def truncate_ip(ip: str) -> str:
    """IPv4 to its /24, IPv6 to its /48; unparseable input becomes "invalid"."""
    norm = normalize_ip(ip)
    if norm == "invalid":
        return norm
    addr = ipaddress.ip_address(norm)
    prefix = 24 if addr.version == 4 else 48
    return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))


def daily_hash(ip: str, day: date, secret: bytes) -> str:
    msg = f"{day.isoformat()}|{normalize_ip(ip)}".encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()[:16]


def secret() -> bytes:
    """HMAC secret from DK_HASH_SECRET, else a random per-process one."""
    global _secret
    if _secret is None:
        env = os.environ.get("DK_HASH_SECRET")
        if env:
            _secret = env.encode()
        else:
            log.warning("DK_HASH_SECRET is not set; using a random per-process secret")
            _secret = secrets.token_bytes(32)
    return _secret


def client_key(
    headers: Mapping[str, str] | None, peer: str | None, session_id: str | None
) -> str:
    """Stable per-client key; "local" only when there is no HTTP request.

    An HTTP request with neither session nor IP gets the shared "anon" key,
    which is rate-limited like any other.
    """
    if headers is None:
        return LOCAL_KEY
    if session_id:
        return f"s:{session_id}"
    ip = client_ip(headers, peer)
    if ip:
        today = datetime.now(timezone.utc).date()
        return f"ip:{daily_hash(ip, today, secret())}"
    return ANON_KEY


def metrics_client(
    headers: Mapping[str, str] | None, peer: str | None, *, today: date | None = None
) -> str:
    """Client id for usage metrics: stable within one ISO week (UTC).

    "local" when there is no HTTP request, "anon" when there is no IP, else
    "w:" + HMAC(secret, "<iso year>-W<iso week>|<truncated IP>")[:16].
    """
    if headers is None:
        return LOCAL_KEY
    ip = client_ip(headers, peer)
    if not ip:
        return ANON_KEY
    day = today or datetime.now(timezone.utc).date()
    year, week, _ = day.isocalendar()
    msg = f"{year}-W{week:02d}|{truncate_ip(ip)}".encode()
    return "w:" + hmac.new(secret(), msg, hashlib.sha256).hexdigest()[:16]


def client_keys(
    headers: Mapping[str, str] | None, peer: str | None, session_id: str | None
) -> list[str]:
    """All rate-limit keys of a client: its hashed IP and, if any, its MCP session.

    ["local"] only when there is no HTTP request; ["anon"] when an HTTP
    request carries neither an IP nor a session.
    """
    if headers is None:
        return [LOCAL_KEY]
    keys: list[str] = []
    ip = client_ip(headers, peer)
    if ip:
        today = datetime.now(timezone.utc).date()
        keys.append(f"ip:{daily_hash(ip, today, secret())}")
    if session_id:
        keys.append(f"s:{session_id}")
    return keys or [ANON_KEY]


def redacted_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items() if k.lower() in _KEPT_HEADERS}


def request_context() -> tuple[dict[str, str] | None, str | None]:
    """(lowercased headers, peer host) of the current HTTP request, or (None, None)."""
    from fastmcp.server.dependencies import get_http_request

    try:
        req = get_http_request()
    except Exception:
        return None, None
    headers = {k.lower(): v for k, v in req.headers.items()}
    return headers, (req.client.host if req.client else None)


_INVALID_ARGS = "Invalid arguments for tool"
_SAFE_LOC = 40


def _loc_text(loc) -> str:
    parts = []
    for p in loc if isinstance(loc, (list, tuple)) else ():
        if isinstance(p, int) or (isinstance(p, str) and p.isidentifier()
                                  and len(p) <= _SAFE_LOC):
            parts.append(str(p))
        else:
            parts.append("?")
    return ".".join(parts) or "-"


def _error_summary(detail) -> str:
    """Error types and locations of a pydantic errors() list; never inputs."""
    if isinstance(detail, list) and all(isinstance(e, Mapping) for e in detail):
        return "; ".join(
            f"{e.get('type', 'error')} at {_loc_text(e.get('loc'))}" for e in detail
        ) or "details withheld"
    return "details withheld"


class ToolArgRedactor(logging.Filter):
    """Strip argument values from FastMCP's "Invalid arguments for tool" logs.

    FastMCP logs pydantic errors() for a bad tool call, and each error carries
    the offending `input` (a search query, a feedback message). Keep only the
    tool name and each error's type and location.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.msg
        if getattr(record, "dk_redacted", False) or not (
                isinstance(msg, str) and msg.startswith(_INVALID_ARGS)):
            return True
        record.dk_redacted = True  # logger and handler filters may both run
        args = record.args if isinstance(record.args, tuple) else ()
        if len(args) >= 1 and isinstance(args[0], str) and "%r" in msg:
            detail = args[1] if len(args) >= 2 else None
            record.msg = _INVALID_ARGS + " %r: %s"
            record.args = (args[0], _error_summary(detail))
        else:
            record.msg = _INVALID_ARGS + " (details withheld)"
            record.args = None
        return True


_redactor = ToolArgRedactor()


def install_tool_arg_redaction() -> None:
    """Add the redactor to fastmcp loggers and to the fastmcp and root handlers.

    Logger filters apply only to records created on that logger, not to
    records propagated from children, so every existing fastmcp logger gets
    it. Handler filters see every record a handler emits, so the handlers
    on the `fastmcp` and root loggers get it too: that covers loggers created
    later. Handlers added after this call are not covered. Idempotent.
    """
    names = ["fastmcp", "fastmcp.server.server"] + [
        n for n in list(logging.root.manager.loggerDict) if n.startswith("fastmcp.")
    ]
    loggers = [logging.getLogger(n) for n in names]
    handlers = logging.getLogger("fastmcp").handlers + logging.getLogger().handlers
    for target in [*loggers, *handlers]:
        if _redactor not in target.filters:
            target.addFilter(_redactor)
