"""Client identity, IP handling and log redaction.

Full IP addresses and query text must never reach the logs. Rate limits and
metrics identify a client by an MCP session id or a per-day keyed hash of
its IP, so the key cannot be linked across days.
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

_secret: bytes | None = None


def client_ip(headers: Mapping[str, str], peer: str | None) -> str | None:
    """Real client IP: cf-connecting-ip, then first x-forwarded-for, then peer."""
    cf = (headers.get("cf-connecting-ip") or "").strip()
    if cf:
        return cf
    fwd = (headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if fwd:
        return fwd
    return peer or None


def truncate_ip(ip: str) -> str:
    """IPv4 to its /24, IPv6 to its /48; unparseable input is not echoed."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "invalid"
    prefix = 24 if addr.version == 4 else 48
    net = ipaddress.ip_network(f"{addr}/{prefix}", strict=False)
    return str(net)


def daily_hash(ip: str, day: date, secret: bytes) -> str:
    msg = f"{day.isoformat()}|{ip}".encode()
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
    """Stable per-client key; "local" when there is no HTTP request."""
    if headers is None:
        return "local"
    if session_id:
        return f"s:{session_id}"
    ip = client_ip(headers, peer)
    if ip:
        today = datetime.now(timezone.utc).date()
        return f"ip:{daily_hash(ip, today, secret())}"
    return "local"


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
