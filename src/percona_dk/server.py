"""
Percona Developer Knowledge — API Server

FastAPI service exposing semantic search and document retrieval
over the ingested Percona documentation corpus.
"""

import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import chromadb
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from percona_dk.lexical import LexicalIndex, lexical_path
from percona_dk import lifecycle, limits, metrics, models, ratelimit
from percona_dk.privacy import client_keys, metrics_client
from percona_dk.retrieval import (
    Source,
    no_docs_note,
    search as run_search,
    to_chroma_shape,
)
from percona_dk.shared import (
    DEFAULT_MAX_CHARS,
    FeedbackCategory,
    FeedbackSeverity,
    append_feedback,
    format_search_markdown,
    paginate,
    resolve_page_url,
)

# Find .env relative to repo root so the server works regardless of cwd.
_pkg_dir = Path(__file__).resolve().parent.parent.parent
_env_dir = Path.cwd()  # default; updated if we find an actual .env
for _candidate in [Path.cwd() / ".env", _pkg_dir / ".env"]:
    if _candidate.is_file():
        _env_dir = _candidate.parent
        load_dotenv(_candidate)
        break
else:
    load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration (shared with ingest.py)
# ---------------------------------------------------------------------------
_raw_data = os.getenv("DATA_DIR", "data")
_data_path = Path(_raw_data)
DATA_DIR = (_env_dir / _data_path).resolve() if not _data_path.is_absolute() else _data_path.resolve()
REPOS_DIR = DATA_DIR / "repos"
CHROMA_DIR = DATA_DIR / "chroma"
FEEDBACK_FILE = DATA_DIR / "feedback.jsonl"

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Percona Developer Knowledge",
    description="Semantic search and retrieval API for Percona documentation",
    version="0.2.0",
)

_startup_time = datetime.now(timezone.utc)

# Module-level cache for the chroma client and collection. Without this the
# DefaultEmbeddingFunction reloads the ~80 MB MiniLM ONNX model and the HNSW
# index reloads from disk on EVERY request, costing ~1-2s per query.
# Caching cuts steady-state latency to ~50-100ms. The systemd ingest unit
# restarts this service on completion, so cache invalidation is automatic.
_collection: chromadb.Collection | None = None
_collection_lock = threading.Lock()


def _get_collection() -> chromadb.Collection:
    global _collection
    if _collection is not None:
        return _collection
    with _collection_lock:
        if _collection is None:
            client = chromadb.PersistentClient(path=str(CHROMA_DIR))
            _collection = client.get_collection(
                models.collection_name(),
                embedding_function=models.embedding_function(),
            )
    return _collection


_lexical: LexicalIndex | None = None


def _get_lexical() -> LexicalIndex:
    """Keyword index next to the collection. Each search opens it fresh
    (read-only), so a re-ingest is picked up without a restart."""
    global _lexical
    if _lexical is None:
        _lexical = LexicalIndex(lexical_path(CHROMA_DIR, models.collection_name()))
    return _lexical


def _warmup() -> None:
    """Pre-load the collection + embedding model so the first user query is fast."""
    try:
        col = _get_collection()
        col.query(query_texts=["warmup"], n_results=1)
        log.info("Collection warmed (%d chunks)", col.count())
        _get_repo_versions()
    except Exception:
        log.warning("Warmup failed; will retry on first request", exc_info=True)
    models.preload_reranker()


_repo_versions_cache: dict[str, list[str]] | None = None
_indexed_repos_cache: set[str] | None = None


def _get_indexed_repos() -> set[str]:
    """Repos with any chunks (incl. unversioned ones that _get_repo_versions
    omits). Cached on success; empty (not cached) on failure."""
    global _indexed_repos_cache
    if _indexed_repos_cache is None:
        try:
            _indexed_repos_cache = lifecycle.repos_with_chunks(_get_collection())
        except Exception:
            log.warning("Failed to list indexed repos", exc_info=True)
            return set()
    return _indexed_repos_cache


def _get_repo_versions() -> dict[str, list[str]]:
    """Return {source_repo: sorted distinct versions} excluding empty values.

    Cached at module level. Built lazily by paginating chroma metadata.
    """
    global _repo_versions_cache
    if _repo_versions_cache is not None:
        return _repo_versions_cache
    out: dict[str, set[str]] = {}
    try:
        col = _get_collection()
        offset = 0
        batch = 5000
        while True:
            res = col.get(include=["metadatas"], limit=batch, offset=offset)
            metas = res.get("metadatas") or []
            if not metas:
                break
            for m in metas:
                v = (m.get("version") or "").strip()
                if v:
                    out.setdefault(m["source_repo"], set()).add(v)
            offset += batch
    except Exception:
        # Not cached: a later call retries (e.g. once the first ingest ran).
        log.warning("Failed to compute repo->versions map", exc_info=True)
        return {}
    _repo_versions_cache = {r: sorted(vs) for r, vs in out.items()}
    return _repo_versions_cache


@app.on_event("startup")
def _on_startup() -> None:
    _warmup()
    metrics.start_purge_thread()


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

class SearchRequest(BaseModel):
    query: str = Field(max_length=limits.MAX_QUERY_CHARS)
    top_k: int = Field(default=5, ge=1, le=limits.MAX_TOP_K)
    version: str | None = Field(
        default=None,
        description=(
            "Optional version filter (e.g. '8.0', '8.4', '7.0'). With "
            "source='docs': that version's docs plus unversioned docs. With "
            "'auto' (default): community posts are also included, ranked "
            "below docs. With 'all': previous behaviour."
        ),
    )
    source: Source = Field(
        default="auto",
        description=(
            "'auto' (default) ranks official docs above forum/blog posts; "
            "'docs' returns docs only; 'community' returns forum/blog only "
            "(version ignored); 'all' applies no source policy. The version "
            "filter applies to docs."
        ),
    )


class SearchResult(BaseModel):
    text: str
    source_repo: str
    version: str | None = None
    file_path: str
    heading_hierarchy: str
    page_url: str
    score: float


class SearchResponse(BaseModel):
    query: str
    results: list[SearchResult]
    suggestion: str | None = None


class FeedbackRequest(BaseModel):
    message: str
    category: FeedbackCategory
    context: str | None = None
    severity: FeedbackSeverity | None = None
    tool_name: str | None = None


class FeedbackResponse(BaseModel):
    id: str
    category: str


class HealthResponse(BaseModel):
    status: str
    doc_count: int
    uptime_seconds: float


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def _known_versions() -> set[str]:
    return {v for vs in _get_repo_versions().values() for v in vs}


def _pooled_search(*args, **kwargs) -> tuple[list, int]:
    """run_search on the bounded pool, as (candidates, CPU ms).

    Busy -> 429, timeout -> 504.
    """
    try:
        return limits.pool().run(metrics.cpu_timed, run_search, *args, **kwargs)
    except limits.Busy:
        raise HTTPException(
            status_code=429, detail="Server busy, retry shortly.",
            headers={"Retry-After": "2"},
        ) from None
    except limits.SearchTimeout:
        raise HTTPException(status_code=504, detail="Search timed out.") from None


def _enforce_rate_limit(request: Request, limiter: ratelimit.RateLimiter) -> None:
    """Raise 429 with Retry-After when this client is over its limit."""
    headers = {k.lower(): v for k, v in request.headers.items()}
    peer = request.client.host if request.client else None
    keys = client_keys(headers, peer, None)
    if not limiter.allow_all(keys):
        raise HTTPException(
            status_code=429, detail="Rate limit reached, retry later.",
            headers={"Retry-After": str(limiter.retry_after_all(keys))},
        )


def _limit_search(request: Request) -> None:
    _enforce_rate_limit(request, ratelimit.search_limiter())


def _record(request: Request, tool: str, started: float, *, results: int,
            top_score: float | None = None, cpu_ms: int = 0,
            query: str | None = None, top_repo: str | None = None) -> None:
    """One metrics event for a request that passed the rate limit. Never raises."""
    try:
        headers = {k.lower(): v for k, v in request.headers.items()}
        peer = request.client.host if request.client else None
        metrics.record(
            tool, client=metrics_client(headers, peer), client_name="rest",
            results=results, top_score=top_score,
            latency_ms=int((time.monotonic() - started) * 1000), cpu_ms=cpu_ms,
            query=query, top_repo=top_repo,
        )
    except Exception as exc:  # noqa: BLE001 - metrics must never fail a call
        log.warning("metrics: could not build %s event: %s", tool, type(exc).__name__)


def _record_search(request: Request, started: float, query: str,
                   cands: list, cpu_ms: int) -> None:
    top = cands[0] if cands else None
    _record(request, "search_percona_docs", started, results=len(cands),
            top_score=round(1.0 - top.distance / 2.0, 4) if top else None,
            cpu_ms=cpu_ms, query=query,
            top_repo=top.meta.get("source_repo") if top else None)


@app.post("/search", response_model=SearchResponse)
def search(req: SearchRequest, request: Request):
    """Semantic search over Percona documentation. Returns top-k ranked chunks."""
    _limit_search(request)
    started = time.monotonic()
    collection = _get_collection()

    cands, cpu_ms = _pooled_search(
        collection, req.query, req.top_k, req.version, req.source,
        _known_versions(), lexical=_get_lexical(),
    )
    results = to_chroma_shape(cands)

    items: list[SearchResult] = []
    if results["documents"] and results["documents"][0]:
        for doc, meta, dist in zip(
            results["documents"][0],
            results["metadatas"][0],
            results["distances"][0],
        ):
            # ChromaDB cosine distance: 0 = identical, 2 = opposite
            # Convert to a 0-1 relevance score
            score = round(1.0 - dist / 2.0, 4)
            items.append(
                SearchResult(
                    text=doc,
                    source_repo=meta["source_repo"],
                    version=meta.get("version") or None,
                    file_path=meta["file_path"],
                    heading_hierarchy=meta["heading_hierarchy"],
                    page_url=meta["page_url"],
                    score=score,
                )
            )

    log.info("search len=%d results=%d", len(req.query), len(items))
    _record_search(request, started, req.query, cands, cpu_ms)

    # If results span multiple versions of any repo and the caller didn't
    # already pass `version`, attach a hint listing the indexed versions
    # so the model can re-run scoped to one. Prevents the failure mode
    # where partial-vs-multi-version retrieval looks like an indexing gap.
    suggestion_parts: list[str] = []
    if not req.version:
        repo_versions = _get_repo_versions()
        repos_in_results = {it.source_repo for it in items if it.version}
        hint_lines = [
            f"  - {r}: {', '.join(repo_versions[r])}"
            for r in sorted(repos_in_results)
            if len(repo_versions.get(r, [])) > 1
        ]
        if hint_lines:
            suggestion_parts.append(
                "Some results above are from repos with multiple indexed "
                "versions. To scope to one version, re-run with `version=X`. "
                "Available versions:\n" + "\n".join(hint_lines)
            )

    # Check if the query might match an unconfigured repo
    max_score = max((r.score for r in items), default=0.0)
    from percona_dk.repo_registry import suggest_repos
    repo_suggestion = suggest_repos(req.query, max_score)
    if repo_suggestion:
        suggestion_parts.append(repo_suggestion.strip())

    note = no_docs_note(req.version, req.source, _known_versions(),
                        [c.meta for c in cands])
    if note:
        suggestion_parts.insert(0, note)
    suggestion = "\n\n".join(suggestion_parts) if suggestion_parts else None
    return SearchResponse(query=req.query, results=items, suggestion=suggestion)


@app.get("/search", response_class=PlainTextResponse)
def search_get(
    request: Request,
    q: str = Query(..., min_length=1, max_length=limits.MAX_QUERY_CHARS, description="Search query"),
    version: str | None = Query(
        default=None,
        description="Optional version filter (e.g. '8.0', '8.4', '7.0'), as for POST /search.",
    ),
    top_k: int = Query(default=5, description="Number of results (clamped to 1-20)."),
    source: Source = Query(
        default="auto",
        description=(
            "'auto' ranks docs above forum/blog; 'docs', 'community' "
            "(version ignored) or 'all' as for POST /search."
        ),
    ),
):
    """Semantic search as Markdown, for agents that can only send GET.

    Returns the same text layout as the `search_percona_docs` MCP tool, so
    an agent's web-fetch tool can search with no MCP connector configured:

        GET /search?q=pxc+bootstrap+first+node&version=8.4&top_k=5
    """
    _limit_search(request)
    started = time.monotonic()
    top_k = max(1, min(top_k, limits.MAX_TOP_K))
    known = _known_versions()
    cands, cpu_ms = _pooled_search(_get_collection(), q, top_k, version, source,
                                   known, lexical=_get_lexical())
    log.info("search len=%d results=%d", len(q), len(cands))
    _record_search(request, started, q, cands, cpu_ms)
    body = format_search_markdown(
        q, to_chroma_shape(cands), version, _get_repo_versions,
        note=no_docs_note(version, source, known, [c.meta for c in cands]),
    )
    return PlainTextResponse(body, media_type="text/markdown; charset=utf-8")


def _resolve_repo_dirs(repo: str) -> list:
    """Find local repo dirs matching `repo`, accepting any of these forms:

      - "percona/pxb-docs"     (full slug, as returned in search results)
      - "pxb-docs"             (short name)
      - "percona_pxb-docs"     (already-underscored form)
      - "percona-forums"       (community sources)

    Returns a list of matching Path objects. A multi-version repo will
    have one entry per version (e.g. percona_pxb-docs__8.0).
    """
    slug = repo.replace("/", "_")
    short = repo.split("/")[-1]
    # Pass 1: exact-or-startswith match against the slug form.
    out = [
        c for c in REPOS_DIR.iterdir()
        if c.is_dir() and (c.name == slug or c.name.startswith(slug + "__"))
    ]
    if out:
        return out
    # Pass 2: substring match against the short name. Catches callers that
    # pass just "pxb-docs" (the slug form would be the same string and
    # wouldn't have matched any dir starting with "percona_").
    return [
        c for c in REPOS_DIR.iterdir()
        if c.is_dir() and short and short in c.name
    ]


@app.get("/document")
def get_document_by_url(
    request: Request,
    url: str = Query(
        ..., min_length=1,
        description="A page URL as printed in a search result, e.g. "
                    "https://docs.percona.com/percona-xtrabackup/8.4/backup-overview.html",
    ),
    max_chars: int = Query(default=DEFAULT_MAX_CHARS, description="Maximum characters of content to return."),
    offset: int = Query(default=0, description="Character offset to start from, for the next page."),
):
    """Retrieve a doc page by its URL, as search results print it.

    Example: GET /document?url=https://docs.percona.com/percona-xtrabackup/8.4/backup-overview.html

    Repo, path and version are resolved from the index, so an 8.4 URL
    returns the 8.4 file. Same response shape as the path form.
    """
    _limit_search(request)
    return _tracked_document(request, _document_by_url, url, max_chars, offset)


def _document_by_url(url: str, max_chars: int, offset: int) -> dict:
    try:
        resolved = resolve_page_url(_get_collection(), url)
    except Exception as exc:
        log.warning("URL resolution failed: %s (url len=%d)",
                type(exc).__name__, len(url))
        resolved = None
    if resolved is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"No indexed page matches URL '{url}'. Pass a URL exactly as "
                "a search_percona_docs result prints it, or use repo + path "
                "(+ version) instead."
            ),
        )
    repo, path, version = resolved
    return _document_page(repo, path, version, max_chars, offset)


@app.get("/document/{repo}/{path:path}")
def get_document(
    request: Request,
    repo: str,
    path: str,
    version: str | None = None,
    max_chars: int = Query(default=DEFAULT_MAX_CHARS, description="Maximum characters of content to return."),
    offset: int = Query(default=0, description="Character offset to start from, for the next page."),
):
    """Retrieve full Markdown content for a given doc page.

    Example: GET /document/psmysql-docs/docs/innodb-show-status.md?version=8.0

    For multi-version repos (psmysql-docs, pxc-docs, pxb-docs,
    pdmysql-docs, psmdb-docs, postgresql-docs), `version` is required;
    when omitted, returns 409 with the available versions in the detail.

    Content longer than `max_chars` (default 30000) is cut at a line
    break and ends with a line giving the `offset` of the next page.
    """
    _limit_search(request)
    return _tracked_document(request, _document_page, repo, path, version,
                             max_chars, offset)


def _tracked_document(request: Request, fn, *args) -> dict:
    """Call a /document handler body and record one get_percona_doc event."""
    started = time.monotonic()
    try:
        page = fn(*args)
    except HTTPException:
        _record(request, "get_percona_doc", started, results=0)
        raise
    _record(request, "get_percona_doc", started, results=1)
    return page


def _document_page(repo: str, path: str, version: str | None, max_chars: int, offset: int) -> dict:
    """Read one doc file and return one page of it as the /document JSON body."""
    max_chars = max(1, min(max_chars, limits.MAX_DOC_CHARS))
    candidates = _resolve_repo_dirs(repo)
    if not candidates:
        raise HTTPException(status_code=404, detail=f"Repo '{repo}' not found in ingested repos")

    if version:
        suffix = f"__{version}"
        target = next((c for c in candidates if c.name.endswith(suffix)), None)
        if target is None:
            available = sorted({c.name.split("__")[-1] for c in candidates if "__" in c.name}) or ["(single-branch)"]
            raise HTTPException(
                status_code=404,
                detail=f"Repo '{repo}' has no local copy at version '{version}'. Available: {', '.join(available)}",
            )
        repo_dir = target
    else:
        single_branch = [c for c in candidates if "__" not in c.name]
        if single_branch:
            repo_dir = single_branch[0]
        else:
            available = sorted({c.name.split("__")[-1] for c in candidates})
            raise HTTPException(
                status_code=409,
                detail=f"Repo '{repo}' has multiple indexed versions: {', '.join(available)}. Specify ?version=X.",
            )

    file_path = repo_dir / path
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail=f"Document '{path}' not found in repo '{repo}'")

    # Security: ensure path doesn't escape the repo dir
    try:
        file_path.resolve().relative_to(repo_dir.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid path")

    content = file_path.read_text(encoding="utf-8", errors="replace")
    if offset > 0 and offset >= len(content):
        raise HTTPException(
            status_code=400,
            detail=f"offset {offset} is past the end of the document ({len(content)} characters).",
        )
    return {
        "repo": repo,
        "version": version,
        "path": path,
        "content": paginate(content, max_chars=max_chars, offset=offset),
        "offset": max(0, offset),
        "total_chars": len(content),
    }


@app.post("/feedback", response_model=FeedbackResponse)
def feedback(req: FeedbackRequest, request: Request):
    """Record an agent's report of a doc or tool problem.

    Appends one JSON line to DATA_DIR/feedback.jsonl, in the same format
    as the `give_feedback` MCP tool. Used by the remote shim's
    give_feedback.
    """
    _enforce_rate_limit(request, ratelimit.feedback_limiter())
    started = time.monotonic()
    try:
        entry = append_feedback(
            FEEDBACK_FILE, req.message, req.category,
            context=req.context, severity=req.severity, tool_name=req.tool_name,
        )
    except OSError:
        log.exception("Failed to write feedback to %s", FEEDBACK_FILE)
        _record(request, "give_feedback", started, results=0)
        raise HTTPException(status_code=500, detail="Feedback could not be saved on the server.")

    log.info("Feedback %s recorded (%s/%s)", entry["id"], req.category, req.severity or "-")
    _record(request, "give_feedback", started, results=1)
    return FeedbackResponse(id=entry["id"], category=req.category)


@app.get("/health", response_model=HealthResponse)
def health():
    """Service health check with doc count and uptime."""
    try:
        collection = _get_collection()
        doc_count = collection.count()
    except Exception:
        doc_count = 0

    uptime = (datetime.now(timezone.utc) - _startup_time).total_seconds()
    return HealthResponse(
        status="ok",
        doc_count=doc_count,
        uptime_seconds=round(uptime, 1),
    )


def main():
    """CLI entrypoint for percona-dk-server."""
    import argparse

    parser = argparse.ArgumentParser(description="Percona DK REST API server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8000, help="Bind port (default 8000)")
    args = parser.parse_args()

    from percona_dk.version_check import print_version_notice
    print_version_notice()
    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port, access_log=False)


@app.get("/versions/{product}")
def versions(product: str = PathParam(max_length=100)):
    """Versions of a product (latest/supported/EOL) and whether each is indexed."""
    from percona_dk.ingest import _REPO_URL_MAP
    result = lifecycle.lookup(
        product, lifecycle.lifecycle_path(CHROMA_DIR), _get_repo_versions(), _REPO_URL_MAP,
        _get_indexed_repos())
    if result.get("error"):
        raise HTTPException(status_code=404, detail=lifecycle.render_markdown(result))
    return result


@app.get("/stats")
def stats():
    """Corpus statistics: total docs, chunks per repo, ingested repos."""
    try:
        collection = _get_collection()
        total = collection.count()
    except Exception:
        return {"total_chunks": 0, "repos": {}}

    # Sample all docs to count per-repo (ChromaDB doesn't support GROUP BY)
    # Use get with limit to pull all metadata
    all_meta = collection.get(include=["metadatas"])
    repo_counts: dict[str, int] = {}
    for meta in all_meta["metadatas"]:
        repo = meta.get("source_repo", "unknown")
        repo_counts[repo] = repo_counts.get(repo, 0) + 1

    # Check which repos are cloned locally
    ingested_repos: list[str] = []
    if REPOS_DIR.exists():
        for d in sorted(REPOS_DIR.iterdir()):
            if d.is_dir() and (d / ".git").exists():
                ingested_repos.append(d.name)

    return {
        "total_chunks": total,
        "chunks_per_repo": repo_counts,
        "ingested_repos": ingested_repos,
    }


if __name__ == "__main__":
    main()
