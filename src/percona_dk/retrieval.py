"""Source policy for search: official docs rank above community content, and
a version filter applies to docs only.

`search` is the single entry point used by the MCP tool, `POST /search`,
`GET /search`. `to_chroma_shape` converts its result back to the dict layout
that `format_search_markdown` and the REST response builder consume.
"""

from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
from dataclasses import dataclass, field, replace
from typing import Literal

from percona_dk import models
from percona_dk.lexical import LexicalIndex, LexicalSource, fts_query, rrf_scores

log = logging.getLogger(__name__)

# source_repo values of community content (see community.py BLOG_SOURCE /
# FORUM_SOURCE). Kept here so the servers need not import the ingest code.
COMMUNITY_SOURCES: frozenset[str] = frozenset(
    {"percona-forums", "percona-community-blog"}
)

Source = Literal["auto", "docs", "community", "all"]

DEFAULT_COMMUNITY_PENALTY = 0.08

# Each query asks for top_k * OVERFETCH_FACTOR chunks (at most OVERFETCH_CAP)
# so that collapsing several chunks of one page still leaves top_k pages.
OVERFETCH_FACTOR = 3
OVERFETCH_CAP = 60

NO_DOCS_NOTE = ("No docs are indexed for version {version}; showing "
                "unversioned docs and community results.")
NO_DOCS_NOTE_DOCS_ONLY = ("No docs are indexed for version {version}; "
                          "showing unversioned docs only.")

# Hybrid mode (dense + keyword, fused with RRF). On unless HYBRID is falsy.
DEFAULT_COMMUNITY_RRF_WEIGHT = 0.7
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})

# Release-notes pages: their rank_score is multiplied by (1 - penalty)
# unless the query asks about releases. Old release notes repeat the
# product name in every intro and otherwise outrank the how-to pages.
DEFAULT_RELEASE_NOTES_PENALTY = 0.3

# A path segment (folder or file stem) that marks release notes:
# ReleaseNotes/, RN/, release-notes/, release_notes.rst, CHANGELOG.md, ...
_RN_SEGMENT = re.compile(r"^(release[-_]?notes.*|rn|changelog)$", re.I)
# Questions about releases: release notes, what's new / what changed,
# changelog, fixes, deprecations, removals, "which version introduced", or
# a specific x.y.z version. Plain verbs ("release the lock", "apply
# changes", "fixed-size") do not count.
_RN_QUERY = re.compile(
    r"\brelease\s+notes?\b|\breleases\b"
    r"|\b(?:which|what|latest|new|next|previous|last|this)\s+(?:\w+\s+)?release\b"
    r"|(?<![\w-])release[sd]?\s+(?:in|of|on|date)\b|\bchangelog\b"
    r"|\bwhat(?:'s|\s+has|\s+have)?\s+changed\b"
    r"|\bchanges?\s+(?:in|since|between)\s+(?:v?\d|version|release|the\s+latest)"
    r"|\bwhat(?:'s|\s+is|\s+are)?\s+new\b|\bnew\s+in\b|\bnew\s+features?\b"
    r"|\bfixe[sd]\s+in\b|\bwhat\s+(?:was|were|is|are|got|has\s+been)\s+fixed\b"
    r"|\bbugs?\b(?:\s+fix(?:es|ed)?)?\s+in\s+v?\d|\bbug\s+fix(?:es)?\b"
    r"|\bdeprecat\w*|\bremoved\s+in\b|\bintroduced\b",
    re.I,
)

# A specific version in a query: 8.4.11-12, 1.20.0, v1.20.0, 8.4.0-8.
# Group 1 is x.y.z, group 2 the optional build suffix. Four-part numbers
# (an IP such as 10.0.0.1) are not versions.
_VERSION_RE = re.compile(
    r"(?<![\w.])v?(\d+\.\d+\.\d+)(?:-(\d+))?(?![\w.-]*\d|\.\d)", re.I)

_penalty_warned = False
_rn_penalty_warned = False
_rrf_weight_warned = False
_lexical_missing_warned = False
_hybrid_warned = False


def _community_penalty() -> float:
    """COMMUNITY_PENALTY from the environment; invalid, non-finite or
    negative values fall back to the default with a warning logged once."""
    global _penalty_warned
    raw = os.getenv("COMMUNITY_PENALTY")
    if raw is None or raw.strip() == "":
        return DEFAULT_COMMUNITY_PENALTY
    try:
        value = float(raw)
    except ValueError:
        value = float("nan")
    if 0 <= value < float("inf"):  # rejects nan, inf and negatives
        return value
    if not _penalty_warned:
        log.warning(
            "Invalid COMMUNITY_PENALTY=%r; using %s",
            raw, DEFAULT_COMMUNITY_PENALTY,
        )
        _penalty_warned = True
    return DEFAULT_COMMUNITY_PENALTY


def _hybrid_enabled() -> bool:
    """HYBRID from the environment. On by default; 0/false/no/off turns it
    off. Unrecognised values keep the default and log one warning."""
    global _hybrid_warned
    raw = os.getenv("HYBRID")
    if raw is None:
        return True
    value = raw.strip().lower()
    if value in _FALSY:
        return False
    if value in _TRUTHY:
        return True
    if not _hybrid_warned:
        log.warning("Invalid HYBRID=%r; keeping the default (on)", raw)
        _hybrid_warned = True
    return True


def _community_rrf_weight() -> float:
    """COMMUNITY_RRF_WEIGHT from the environment: the factor on community
    lists' RRF contributions in auto mode. Invalid, non-finite or negative
    values fall back to the default with a warning logged once."""
    global _rrf_weight_warned
    raw = os.getenv("COMMUNITY_RRF_WEIGHT")
    if raw is None or raw.strip() == "":
        return DEFAULT_COMMUNITY_RRF_WEIGHT
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and value >= 0:
        return value
    if not _rrf_weight_warned:
        log.warning("Invalid COMMUNITY_RRF_WEIGHT=%r; using %s",
                    raw, DEFAULT_COMMUNITY_RRF_WEIGHT)
        _rrf_weight_warned = True
    return DEFAULT_COMMUNITY_RRF_WEIGHT


def release_notes_penalty() -> float:
    """RELEASE_NOTES_PENALTY from the environment, in [0, 1]; 0 turns the
    demotion off. Invalid values fall back to the default, warning once."""
    global _rn_penalty_warned
    raw = os.getenv("RELEASE_NOTES_PENALTY")
    if raw is None or raw.strip() == "":
        return DEFAULT_RELEASE_NOTES_PENALTY
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if 0 <= value <= 1:  # rejects nan and inf
        return value
    if not _rn_penalty_warned:
        log.warning("Invalid RELEASE_NOTES_PENALTY=%r; using %s",
                    raw, DEFAULT_RELEASE_NOTES_PENALTY)
        _rn_penalty_warned = True
    return DEFAULT_RELEASE_NOTES_PENALTY


def is_release_notes(meta: dict) -> bool:
    """True for an official docs chunk from a release-notes page, judged by
    its file path (or page URL when there is none)."""
    if meta.get("source_repo") in COMMUNITY_SOURCES:
        return False
    path = meta.get("file_path") or meta.get("page_url") or ""
    for segment in path.split("/"):
        stem = segment.rsplit(".", 1)[0] if "." in segment else segment
        if _RN_SEGMENT.match(stem):
            return True
    return False


def wants_release_notes(query: str) -> bool:
    """True when the query asks about releases, changes or a specific
    x.y.z version: release notes are then not demoted."""
    return (_RN_QUERY.search(query) is not None
            or _VERSION_RE.search(query) is not None)


def is_release_of_query_version(meta: dict, query: str) -> bool:
    """True for a release-notes page whose path names a version the query
    asks about. x.y.z-n must match exactly (8.4.11-1 is not 8.4.11-12);
    x.y.z alone also matches any build of it (8.0.36 matches 8.0.36-28).
    A leading "v" in the query is ignored."""
    if not is_release_notes(meta):
        return False
    path = meta.get("file_path") or meta.get("page_url") or ""
    for xyz, build in _VERSION_RE.findall(query):
        if build:
            pattern = rf"(?<![\d.]){re.escape(xyz)}-{build}(?!\d|\.\d)"
        else:
            pattern = rf"(?<![\d.]){re.escape(xyz)}(?!\d|\.\d)"
        if re.search(pattern, path):
            return True
    return False


def adjust_release_notes(cands: list[Candidate],
                         query: str) -> list[Candidate]:
    """New list, re-sorted, with release-notes rank scores adjusted by
    RELEASE_NOTES_PENALTY (p). Queries not about releases: release-notes
    pages score (1 - p) times. Release queries naming an x.y.z version:
    release notes of that version score 1 / (1 - p) times, so they beat
    the notes of neighbouring versions. Works for both cosine (dense) and
    RRF (hybrid) rank scores."""
    penalty = release_notes_penalty()
    if penalty == 0 or not cands:
        return cands
    if wants_release_notes(query):
        factor, hit = 1 / (1 - penalty) if penalty < 1 else 1.0, (
            lambda c: is_release_of_query_version(c.meta, query))
    else:
        factor, hit = 1 - penalty, (lambda c: is_release_notes(c.meta))
    out = [replace(c, rank_score=c.rank_score * factor) if hit(c) else c
           for c in cands]
    out.sort(key=lambda c: c.rank_score, reverse=True)
    return out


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


def no_docs_note(version: str | None, source: Source,
                 known_versions: set[str],
                 metadatas: list[dict]) -> str | None:
    """The note for a version no docs are tagged with, or None.

    No note without a version, for source="community" (version ignored),
    or when known_versions is empty (versions map unavailable: unknown is
    not the same as missing). Also none when a returned doc's URL is
    published under that version, as for single-branch products such as
    PMM (version="3"): their docs are untagged but match.
    """
    if (not version or source == "community" or not known_versions
            or version in known_versions):
        return None
    segment = f"/{version}/"
    if any(m.get("source_repo") not in COMMUNITY_SOURCES
           and segment in (m.get("page_url") or "") for m in metadatas):
        return None
    template = NO_DOCS_NOTE_DOCS_ONLY if source == "docs" else NO_DOCS_NOTE
    return template.format(version=version)


@dataclass
class Candidate:
    id: str
    text: str
    meta: dict = field(default_factory=dict)
    distance: float = 0.0
    rank_score: float = 0.0


def _query_kwargs(query: str, embedding: list[float] | None) -> dict:
    if embedding is None:
        return {"query_texts": [query]}
    return {"query_embeddings": [embedding]}


def _embed_query(collection, query: str) -> list[float] | None:
    """Embed the query once for a hybrid request (dense legs plus the
    id-filtered query). Uses the collection's own query embedding, as
    `query(query_texts=...)` does; None (each query embeds the text itself)
    if this chromadb has no such method or embedding fails."""
    embed = getattr(collection, "_embed", None)
    if embed is None:
        return None
    try:
        return [float(x) for x in embed(input=[query], is_query=True)[0]]
    except Exception as e:
        log.warning("Could not embed query once (%s); embedding per query", e)
        return None


def _query(collection, query: str, n: int, where: dict | None,
           penalty: float = 0.0,
           embedding: list[float] | None = None) -> list[Candidate]:
    res = collection.query(**_query_kwargs(query, embedding), n_results=n,
                           where=where)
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


@dataclass(frozen=True)
class _Leg:
    """One source list of a request: the Chroma filter and the matching
    keyword-index filter, plus its rank penalty and RRF weight."""
    where: dict | None
    lex_sources: LexicalSource
    lex_version: str | None
    penalty: float = 0.0
    weight: float = 1.0


def _legs(source: Source, version: str | None) -> list[_Leg]:
    if source == "docs":
        return [_Leg(docs_where(version), "docs", version)]
    if source == "community":
        return [_Leg(community_where(), "community", None)]
    if source == "all":
        from percona_dk.shared import version_where
        return [_Leg(version_where(version), "all", version)]
    if source == "auto":
        return [
            _Leg(docs_where(version), "docs", version),
            _Leg(community_where(), "community", None,
                 penalty=_community_penalty(),
                 weight=_community_rrf_weight()),
        ]
    raise ValueError(f"unknown source {source!r}")


def _lexical_usable(lexical: LexicalIndex | None) -> bool:
    global _lexical_missing_warned
    if lexical is None or not _hybrid_enabled():
        return False
    if lexical.exists:
        return True
    if not _lexical_missing_warned:
        log.warning("Keyword index %s not found; using vector search only. "
                    "Build it with: python -m percona_dk.ingest "
                    "--rebuild-lexical", lexical.path)
        _lexical_missing_warned = True
    return False


def _fetch_by_ids(collection, query: str, ids: list[str],
                  embedding: list[float] | None) -> list[Candidate]:
    """Candidates with real cosine distances for ids only the keyword index
    returned. Ids the collection does not hold are dropped."""
    if not ids:
        return []
    try:
        present = collection.get(ids=ids, include=[])["ids"]
        if not present:
            return []
        res = collection.query(**_query_kwargs(query, embedding), ids=present,
                               n_results=len(present))
    except Exception as e:  # index changed under us: skip these ids
        log.warning("Could not fetch keyword-only hits: %s", e)
        return []
    return [
        Candidate(id=i, text=doc, meta=meta, distance=dist)
        for i, doc, meta, dist in zip(
            res["ids"][0], res["documents"][0],
            res["metadatas"][0], res["distances"][0],
        )
    ]


def _keyword_lists(query: str, n: int, legs: list[_Leg],
                   lexical: LexicalIndex) -> list[list[str]] | None:
    """Keyword-index id list per leg, or None when the request should be
    vectors only: no keyword tokens, no keyword hits, or an index error."""
    if fts_query(query) is None:
        return None
    try:
        lists = [[i for i, _ in lexical.search(query, n, leg.lex_sources,
                                               leg.lex_version)]
                 for leg in legs]
    except sqlite3.Error as e:
        log.warning("Keyword search failed (%s); using vector search only", e)
        return None
    if not any(lists):
        return None
    return lists


def _hybrid(collection, query: str, n: int, legs: list[_Leg],
            lex: list[list[str]]) -> list[Candidate]:
    """Fuse dense and keyword lists of every leg with RRF. The query is
    embedded once for all Chroma queries of the request."""
    embedding = _embed_query(collection, query)
    dense = [_query(collection, query, n, leg.where, embedding=embedding)
             for leg in legs]
    by_id = {c.id: c for cands in dense for c in cands}
    scores = rrf_scores(
        [[c.id for c in cands] for cands in dense] + lex,
        weights=[leg.weight for leg in legs] * 2,
    )
    missing = [i for i in scores if i not in by_id]
    by_id.update({c.id: c for c in
                  _fetch_by_ids(collection, query, missing, embedding)})
    fused = [
        Candidate(id=i, text=by_id[i].text, meta=by_id[i].meta,
                  distance=by_id[i].distance, rank_score=score)
        for i, score in scores.items() if i in by_id
    ]
    fused.sort(key=lambda c: c.rank_score, reverse=True)
    return fused


def search(
    collection,
    query: str,
    top_k: int,
    version: str | None,
    source: Source,
    known_versions: set[str],
    *,
    lexical: LexicalIndex | None = None,
) -> list[Candidate]:
    """Search under the source policy; candidates come back in final order.

    docs: official docs only (version filter applies). community: forum and
    blog only (version ignored). all: no source policy, version filter as
    before. auto: docs and community are queried separately, community gets
    a rank penalty, and the two lists merge by rank_score. Every mode
    collapses to one result per page (best-ranked chunk) after merging.

    Hybrid mode (on by default; HYBRID=0 turns it off; needs `lexical` and
    the keyword index to have hits for the query): each source list is also
    searched in the keyword index and all lists are fused with RRF (community lists weighted
    by COMMUNITY_RRF_WEIGHT in auto). rank_score is then the fused score;
    distance stays the real cosine distance. Without keyword hits the
    request is vectors only, exactly as with HYBRID=0.
    """
    # known_versions is rendered by the caller (note for unindexed versions);
    # retrieval itself needs only the filters.
    n = min(top_k * OVERFETCH_FACTOR, OVERFETCH_CAP)
    legs = _legs(source, version)
    lex = (_keyword_lists(query, n, legs, lexical)
           if _lexical_usable(lexical) else None)
    if lex is not None:
        found = _hybrid(collection, query, n, legs, lex)
    else:
        dense = [_query(collection, query, n, leg.where, leg.penalty)
                 for leg in legs]
        found = [c for cands in dense for c in cands]
        if len(dense) > 1:
            found.sort(key=lambda c: c.rank_score, reverse=True)
    return _finish(adjust_release_notes(found, query), query, top_k)


def _finish(found: list[Candidate], query: str,
            top_k: int) -> list[Candidate]:
    """Optional rerank (RERANKER), then one result per page. The rerank
    runs after adjust_release_notes and may reorder its result: the
    adjustment then only decides which candidates reach the reranker."""
    return collapse_by_page(models.rerank(query, found, top_k), top_k)


def chunk_body(text: str, context: str) -> str:
    """A chunk's text without its leading context line (ingest prefixes
    docs chunks with "site > heading path" and a blank line, and stores
    that line in the `context` metadata)."""
    lead = f"{context}\n\n"
    return text[len(lead):] if context and text.startswith(lead) else text


def to_chroma_shape(cands: list[Candidate]) -> dict:
    """Chroma's query-result layout (one query) for the formatters. The
    context line is dropped from the text: it is for embedding and keyword
    search, and the formatters show the heading path already."""
    return {
        "ids": [[c.id for c in cands]],
        "documents": [[chunk_body(c.text, c.meta.get("context") or "")
                       for c in cands]],
        "metadatas": [[c.meta for c in cands]],
        "distances": [[c.distance for c in cands]],
    }
