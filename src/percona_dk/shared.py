"""
Helpers shared by the MCP server (mcp_server.py), the REST API (server.py)
and the remote shim (mcp_remote_shim.py).

Kept free of module-level config so both servers can pass in their own
cached collection and repo->versions map. chromadb is imported for type
hints only, so the shim can use this module without loading it.
"""

from __future__ import annotations

import json
import os
import re
import stat
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator, Literal

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

if TYPE_CHECKING:
    import chromadb


def version_where(version: str | None) -> dict | None:
    """Chroma `where` filter for a version-scoped search.

    Matches the requested version plus version-agnostic content (empty
    version) so single-branch repos and community content still surface.
    """
    if not version:
        return None
    return {"$or": [
        {"version": {"$eq": version}},
        {"version": {"$eq": ""}},
    ]}


def _score(distance: float) -> float:
    # ChromaDB cosine distance: 0 = identical, 2 = opposite.
    # Convert to a 0-1 relevance score.
    return round(1.0 - distance / 2.0, 4)


def format_search_markdown(
    query: str,
    results: dict,
    version: str | None,
    get_repo_versions: Callable[[], dict[str, list[str]]],
    *,
    note: str | None = None,
) -> str:
    """Render a chroma query result as the Markdown layout agents see.

    Used by the `search_percona_docs` MCP tool and by `GET /search`, so
    both surfaces return identical text. `note` (e.g. retrieval.no_docs_note)
    is put first, also when there are no results.
    """
    from percona_dk.repo_registry import suggest_repos

    prefix = f"{note}\n\n" if note else ""
    if not results["documents"] or not results["documents"][0]:
        msg = prefix + "No results found for your query."
        suggestion = suggest_repos(query, 0.0)
        if suggestion:
            msg += suggestion
        return msg

    output_parts: list[str] = []
    for i, (doc, meta, dist) in enumerate(
        zip(results["documents"][0], results["metadatas"][0], results["distances"][0])
    ):
        version_meta = meta.get("version") or ""
        version_line = f"**Version:** {version_meta}\n" if version_meta else ""
        output_parts.append(
            f"### Result {i + 1} (relevance: {_score(dist)})\n"
            f"**Source:** {meta['source_repo']} - `{meta['file_path']}`\n"
            f"{version_line}"
            f"**Section:** {meta['heading_hierarchy']}\n"
            f"**URL:** {meta['page_url']}\n\n"
            f"{doc}\n"
        )

    output = "\n---\n".join(output_parts)

    output = prefix + output

    # If any returned chunk is from a multi-version repo, hint that the
    # caller can scope to a specific version. Helps the model avoid
    # assuming a repo is "only partially indexed" when it's actually
    # split across version-tagged subsets.
    if not version:
        repo_versions = get_repo_versions()
        repos_in_results = {
            meta["source_repo"]
            for meta in results["metadatas"][0]
            if meta.get("version")
        }
        hint_lines = [
            f"  - {r}: {', '.join(repo_versions[r])}"
            for r in sorted(repos_in_results)
            if len(repo_versions.get(r, [])) > 1
        ]
        if hint_lines:
            output += (
                "\n\n---\n"
                "Some results above are from repos with multiple indexed "
                "versions. To scope to one version, re-run with the "
                "`version` argument. Available versions:\n"
                + "\n".join(hint_lines)
            )

    # Check if the query might match an unconfigured repo
    max_score = max((_score(d) for d in results["distances"][0]), default=0.0)
    suggestion = suggest_repos(query, max_score)
    if suggestion:
        output += suggestion

    return output


# ---------------------------------------------------------------------------
# Page URL -> (repo, path, version)
# ---------------------------------------------------------------------------

_FORUM_TOPIC_RE = re.compile(r"^https://forums\.percona\.com/t/[^/]+/\d+$")


def url_candidates(url: str) -> list[str]:
    """Spellings of `url` that may match a stored `page_url`, best first.

    Search results print the canonical form, but agents also paste browser
    URLs: http vs https, a #fragment or ?query, a trailing slash instead of
    `.html`, or a forum topic link without the post number.
    """
    u = url.strip().split("#", 1)[0].split("?", 1)[0]
    if u.startswith("http://"):
        u = "https://" + u[len("http://"):]
    elif not u.startswith("https://"):
        u = "https://" + u.lstrip("/")

    cands = [u]
    if u.endswith("/index.html"):
        cands.append(u[: -len("index.html")])
    elif u.endswith(".html"):
        stem = u[: -len(".html")]
        cands += [stem + "/", stem]
    elif u.endswith("/"):
        stem = u.rstrip("/")
        cands += [stem + ".html", stem]
    else:
        cands += [u + ".html", u + "/"]
        if _FORUM_TOPIC_RE.match(u):
            cands.append(u + "/1")  # topic link -> its first post

    seen: set[str] = set()
    return [c for c in cands if not (c in seen or seen.add(c))]


def resolve_page_url(
    collection: chromadb.Collection, url: str
) -> tuple[str, str, str | None] | None:
    """Map a page URL to (source_repo, file_path, version) via chunk metadata.

    Returns None when no indexed chunk carries a matching `page_url`.
    `version` is None for single-branch repos and community content.
    """
    cands = url_candidates(url)
    res = collection.get(
        where={"page_url": {"$in": cands}},
        include=["metadatas"],
        limit=50,
    )
    metas = res.get("metadatas") or []
    for cand in cands:
        for m in metas:
            if m.get("page_url") == cand:
                return m["source_repo"], m["file_path"], (m.get("version") or None)
    return None


# ---------------------------------------------------------------------------
# Pagination for large documents
# ---------------------------------------------------------------------------

DEFAULT_MAX_CHARS = 30000


def paginate(text: str, max_chars: int = DEFAULT_MAX_CHARS, offset: int = 0) -> str:
    """Return one page of `text`, starting at character `offset`.

    Pages end on a line break when one falls in the second half of the
    window, so Markdown isn't cut mid-line. A truncated page ends with a
    line giving the `offset` for the next call.
    """
    max_chars = max(1, max_chars)
    offset = max(0, offset)
    total = len(text)

    if offset == 0 and total <= max_chars:
        return text
    if offset >= total:
        return (
            f"Error: offset {offset} is past the end of the document "
            f"({total} characters)."
        )

    end = min(offset + max_chars, total)
    if end < total:
        newline = text.rfind("\n", offset + max_chars // 2, end)
        if newline != -1:
            end = newline + 1

    page = text[offset:end]
    if offset > 0:
        page = f"[Continued from character {offset} of {total}.]\n\n" + page
    if end < total:
        page = page.rstrip("\n") + (
            f"\n\n---\n[Truncated: showing characters {offset}-{end} of {total}. "
            f"To read the next page, call get_percona_doc again with the same "
            f"arguments and offset={end}.]"
        )
    return page


# ---------------------------------------------------------------------------
# Agent feedback log
# ---------------------------------------------------------------------------

FeedbackCategory = Literal["documentation", "product", "mcp_server", "other"]
FeedbackSeverity = Literal["high", "medium", "low"]

FEEDBACK_MAX_CHARS = 2000  # per field; keeps a shared instance's log bounded
FEEDBACK_RETENTION_DAYS = 90
_feedback_lock = threading.Lock()

REDACTED = "[redacted]"
# Scrubbing runs on at most this many characters per field, before the
# final clip, so a huge request can't make the regexes slow.
_SCRUB_INPUT_CHARS = 4 * FEEDBACK_MAX_CHARS
_TOOL_NAME_MAX_CHARS = 100
_OCTET = r"(?:25[0-5]|2[0-4]\d|1?\d?\d)"
_KEY_WORDS = r"(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key)"
# A key word may be followed only by these, so DB_PASSWORD and secret_key
# match but password_lifetime, max_tokens and tokenizer do not.
_KEY_SUFFIX = r"(?:[_-]?(?:key|id|hash|value))?"
# Applied in order. Each pattern targets a secret shape that agents might
# paste from a user's environment; ordinary doc text (key=value settings,
# versions, docs URLs) must pass through unchanged. Every repetition that
# can backtrack is bounded, so the cost stays linear in the input.
_SECRET_PATTERNS: list[tuple[re.Pattern, str]] = [
    # PEM block, up to its END line or, if cut off, to the end of the text.
    (re.compile(r"-----BEGIN [A-Z0-9 ]{1,40}-----"
                r"(?:.{0,8000}?-----END [A-Z0-9 ]{1,40}-----|.*)", re.S), REDACTED),
    (re.compile(r"\b([a-z][a-z0-9+.-]{0,31}://)[^/\s@]{1,256}@", re.I), rf"\1{REDACTED}@"),
    (re.compile(r"\bBearer[ \t]+[A-Za-z0-9._~+/=-]{8,}", re.I), f"Bearer {REDACTED}"),
    # Basic credentials are base64: require a digit, +, / or = so prose
    # ("Basic authentication") is left alone.
    (re.compile(r"\bBasic[ \t]+(?=[A-Za-z]{0,512}[0-9+/=])[A-Za-z0-9+/]{8,512}={0,2}", re.I),
     f"Basic {REDACTED}"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), REDACTED),
    # NAME=value, NAME: value, "name": "value", where NAME ends in a key
    # word: DB_PASSWORD, access_token, client_secret, MYSQL_PWD, api-key.
    (re.compile(rf"(?<![A-Za-z0-9])([A-Za-z0-9_.-]{{0,40}}{_KEY_WORDS}{_KEY_SUFFIX})"
                r"([\"']?[ \t]*[=:][ \t]*)"
                r"(\"[^\"\n]{0,512}\"|'[^'\n]{0,512}'|[^\s,;}\"']{1,512})", re.I),
     rf"\1\2{REDACTED}"),
    (re.compile(rf"(?<![\d.]){_OCTET}(?:\.{_OCTET}){{3}}(?!\.?\d)"), REDACTED),
]


def scrub_secrets(text: str) -> str:
    """Replace passwords, tokens, keys, URI credentials, PEM blocks and IPv4s.

    Callers with untrusted input should cut it first (append_feedback does).
    """
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def append_feedback(
    feedback_file: Path,
    message: str,
    category: str,
    context: str | None = None,
    severity: str | None = None,
    tool_name: str | None = None,
) -> dict:
    """Append one feedback entry as a JSON line to `feedback_file`.

    Used by the `give_feedback` MCP tool and by `POST /feedback`, so both
    write the same format. Returns the entry written (with its short
    `id`). `message`, `context` and `tool_name` are scrubbed of secrets,
    then clipped (FEEDBACK_MAX_CHARS; 100 for tool_name). Raises OSError
    if the file can't be written.
    """
    def _clip(value: str | None, limit: int = FEEDBACK_MAX_CHARS) -> str | None:
        if not value:
            return value
        return scrub_secrets(value[:_SCRUB_INPUT_CHARS])[:limit]

    entry = {
        "id": uuid.uuid4().hex[:12],
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "category": category,
        "severity": severity,
        "tool_name": _clip(tool_name, _TOOL_NAME_MAX_CHARS),
        "message": _clip(message),
        "context": _clip(context),
    }
    with _feedback_locked(feedback_file):
        with feedback_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


@contextmanager
def _feedback_locked(feedback_file: Path) -> Iterator[None]:
    """Exclusive access to the feedback file across threads and processes.

    The MCP and REST servers may share one DATA_DIR, and purge rewrites the
    file, so appends and purges take an flock on a sibling .lock file (the
    data file itself is replaced by purge, so it can't hold the lock).
    Without fcntl (Windows) only threads of this process are serialised.
    """
    with _feedback_lock:
        feedback_file.parent.mkdir(parents=True, exist_ok=True)
        if fcntl is None:
            yield
            return
        lock_path = feedback_file.with_name(feedback_file.name + ".lock")
        with open(lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def _entry_time(line: str) -> datetime | None:
    try:
        ts = datetime.fromisoformat(json.loads(line)["timestamp"])
    except (ValueError, TypeError, KeyError):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def purge_feedback(feedback_file: Path, now: datetime,
                   days: int = FEEDBACK_RETENTION_DAYS) -> int:
    """Drop entries older than `days`; return how many were removed.

    Lines without a readable timestamp are kept. The file is rewritten
    atomically, and only when something was removed.
    """
    if not feedback_file.exists():
        return 0
    cutoff = now - timedelta(days=days)
    with _feedback_locked(feedback_file):
        # surrogateescape round-trips any bytes that aren't valid UTF-8.
        text = feedback_file.read_text(encoding="utf-8", errors="surrogateescape")
        # Split on "\n" only: entries may hold U+2028 and other characters
        # that str.splitlines() would also split on.
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        kept = [ln for ln in lines if (t := _entry_time(ln)) is None or t >= cutoff]
        removed = len(lines) - len(kept)
        if removed:
            tmp = feedback_file.with_name(feedback_file.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                         stat.S_IMODE(feedback_file.stat().st_mode))
            with open(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
                f.write("".join(ln + "\n" for ln in kept))
            os.replace(tmp, feedback_file)
    return removed
