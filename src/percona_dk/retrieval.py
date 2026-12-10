"""Source policy for search: official docs rank above community content, and
a version filter applies to docs only.

`search` is the single entry point used by the MCP tool, `POST /search`,
`GET /search`. `to_chroma_shape` converts its result back to the dict layout
that `format_search_markdown` and the REST response builder consume.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Literal

log = logging.getLogger(__name__)

# source_repo values of community content (see community.py BLOG_SOURCE /
# FORUM_SOURCE). Kept here so the servers need not import the ingest code.
COMMUNITY_SOURCES: frozenset[str] = frozenset(
    {"percona-forums", "percona-community-blog"}
)

Source = Literal["auto", "docs", "community", "all"]

DEFAULT_COMMUNITY_PENALTY = 0.05

# Each query asks for top_k * OVERFETCH_FACTOR chunks (at most OVERFETCH_CAP)
# so that collapsing several chunks of one page still leaves top_k pages.
OVERFETCH_FACTOR = 3
OVERFETCH_CAP = 60

NO_DOCS_NOTE = "No docs are indexed for version {version}; showing community results."

_penalty_warned = False


def _community_penalty() -> float:
    """COMMUNITY_PENALTY from the environment; invalid values fall back to
    the default with a warning logged once."""
    global _penalty_warned
    raw = os.getenv("COMMUNITY_PENALTY")
    if raw is None or raw.strip() == "":
        return DEFAULT_COMMUNITY_PENALTY
    try:
        return float(raw)
    except ValueError:
        if not _penalty_warned:
            log.warning(
                "Invalid COMMUNITY_PENALTY=%r; using %s",
                raw, DEFAULT_COMMUNITY_PENALTY,
            )
            _penalty_warned = True
        return DEFAULT_COMMUNITY_PENALTY


def docs_where(version: str | None) -> dict:
    """Filter for official docs: not community, and (when `version`) tagged
    with that version or version-agnostic (empty version)."""
    not_community = {"source_repo": {"$nin": sorted(COMMUNITY_SOURCES)}}
    if not version:
        return not_community
    return {"$and": [
        not_community,
        {"$or": [
            {"version": {"$eq": version}},
            {"version": {"$eq": ""}},
        ]},
    ]}


def community_where() -> dict:
    return {"source_repo": {"$in": sorted(COMMUNITY_SOURCES)}}


@dataclass
class Candidate:
    id: str
    text: str
    meta: dict = field(default_factory=dict)
    distance: float = 0.0
    rank_score: float = 0.0


def _query(collection, query: str, n: int, where: dict | None,
           penalty: float = 0.0) -> list[Candidate]:
    res = collection.query(query_texts=[query], n_results=n, where=where)
    if not res.get("ids") or not res["ids"][0]:
        return []
    return [
        Candidate(
            id=i, text=doc, meta=meta, distance=dist,
            rank_score=1.0 - dist / 2.0 - penalty,
        )
        for i, doc, meta, dist in zip(
            res["ids"][0], res["documents"][0],
            res["metadatas"][0], res["distances"][0],
        )
    ]


# Forum page_url is <base>/t/<slug>/<topic>/<post> (community.py); every
# post of a thread is one page for collapsing.
_FORUM_SOURCE = "percona-forums"


def _page_key(c: Candidate) -> str:
    url = c.meta.get("page_url")
    if not url:
        return f"\0id:{c.id}"
    if c.meta.get("source_repo") == _FORUM_SOURCE:
        topic_url, _, post = url.rpartition("/")
        if post.isdigit() and topic_url.rpartition("/")[2].isdigit():
            return topic_url
    return url


def collapse_by_page(cands: list[Candidate], top_k: int) -> list[Candidate]:
    """Keep the first (best) candidate per page, preserving order, and
    return at most top_k. A page is a page_url, except that all posts of one
    forum thread are one page (the best post's chunk and URL are kept).
    Candidates without a page_url are never merged: each counts as its own
    page."""
    seen: set[str] = set()
    out: list[Candidate] = []
    for c in cands:
        key = _page_key(c)
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
        if len(out) >= top_k:
            break
    return out


def search(
    collection,
    query: str,
    top_k: int,
    version: str | None,
    source: Source,
    known_versions: set[str],
) -> list[Candidate]:
    """Search under the source policy; candidates come back in final order.

    docs: official docs only (version filter applies). community: forum and
    blog only (version ignored). all: no source policy, version filter as
    before. auto: docs and community are queried separately, community gets
    a rank penalty, and the two lists merge by rank_score. Every mode
    collapses to one result per page (best-ranked chunk) after merging.
    """
    # known_versions is rendered by the caller (note for unindexed versions);
    # retrieval itself needs only the filters.
    n = min(top_k * OVERFETCH_FACTOR, OVERFETCH_CAP)
    if source == "docs":
        found = _query(collection, query, n, docs_where(version))
    elif source == "community":
        found = _query(collection, query, n, community_where())
    elif source == "all":
        from percona_dk.shared import version_where
        found = _query(collection, query, n, version_where(version))
    elif source == "auto":
        docs = _query(collection, query, n, docs_where(version))
        community = _query(
            collection, query, n, community_where(), _community_penalty()
        )
        found = sorted(docs + community, key=lambda c: c.rank_score,
                       reverse=True)
    else:
        raise ValueError(f"unknown source {source!r}")
    return collapse_by_page(found, top_k)


def to_chroma_shape(cands: list[Candidate]) -> dict:
    """Chroma's query-result layout (one query) for the formatters."""
    return {
        "ids": [[c.id for c in cands]],
        "documents": [[c.text for c in cands]],
        "metadatas": [[c.meta for c in cands]],
        "distances": [[c.distance for c in cands]],
    }
