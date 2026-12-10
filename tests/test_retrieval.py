"""Source policy: docs rank above community content; the version filter
applies to docs only. In-memory chroma with a deterministic embedding."""

import hashlib
import itertools
import re

import chromadb
import pytest
from chromadb import Documents, EmbeddingFunction, Embeddings

from percona_dk import retrieval
from percona_dk.retrieval import (
    COMMUNITY_SOURCES,
    OVERFETCH_CAP,
    OVERFETCH_FACTOR,
    Candidate,
    collapse_by_page,
    community_where,
    docs_where,
    search,
    to_chroma_shape,
)
from percona_dk.shared import format_search_markdown, version_where

_counter = itertools.count()


class FakeEmbedding(EmbeddingFunction):
    """Words hashed into 16 dims: deterministic and offline."""

    def __init__(self) -> None:
        pass

    def __call__(self, input: Documents) -> Embeddings:
        out = []
        for text in input:
            vec = [0.0] * 16
            for word in re.findall(r"\w+", text.lower()):
                vec[int(hashlib.md5(word.encode()).hexdigest(), 16) % 16] += 1.0
            out.append(vec)
        return out

    @staticmethod
    def name() -> str:
        return "test-fake16"

    def get_config(self) -> dict:
        return {}

    @staticmethod
    def build_from_config(config: dict) -> "FakeEmbedding":
        return FakeEmbedding()


def _meta(repo, version, path, page=None):
    return {"source_repo": repo, "version": version, "file_path": path,
            "heading_hierarchy": "H", "page_url": f"https://x/{page or path}"}


def _make(rows):
    client = chromadb.EphemeralClient()
    col = client.create_collection(
        f"c{next(_counter)}_{id(rows)}",
        embedding_function=FakeEmbedding(),
        metadata={"hnsw:space": "cosine"},
    )
    col.add(ids=[r[0] for r in rows], documents=[r[1] for r in rows],
            metadatas=[_meta(r[2], r[3], r[0], r[4] if len(r) > 4 else None)
                       for r in rows])
    return col


ROWS = [
    ("d84a", "pxc bootstrap first node galera cluster", "percona/pxc-docs", "8.4"),
    ("d84b", "pxc backup restore xtrabackup", "percona/pxc-docs", "8.4"),
    ("d80", "pxc bootstrap first node legacy", "percona/pxc-docs", "8.0"),
    ("pmm", "pmm server dashboards install", "percona/pmm-docs", ""),
    ("f1", "pxc bootstrap first node galera cluster", "percona-forums", ""),
    ("f2", "random forum chatter about replication lag", "percona-forums", ""),
]
KNOWN = {"8.4", "8.0"}


@pytest.fixture
def col():
    return _make(ROWS)


def ids(cands):
    return [c.id for c in cands]


def test_constants_and_filters():
    assert COMMUNITY_SOURCES == {"percona-forums", "percona-community-blog"}
    assert community_where() == {"source_repo": {"$in": sorted(COMMUNITY_SOURCES)}}
    assert docs_where(None) == {"source_repo": {"$nin": sorted(COMMUNITY_SOURCES)}}
    w = docs_where("8.4")
    assert {"source_repo": {"$nin": sorted(COMMUNITY_SOURCES)}} in w["$and"]


def test_auto_ranks_docs_above_equal_forum(col):
    out = search(col, "pxc bootstrap first node galera cluster", 6, None, "auto", KNOWN)
    assert ids(out).index("d84a") < ids(out).index("f1")
    assert isinstance(out[0], Candidate)


def test_version_filter_does_not_admit_forum_in_docs_mode(col):
    out = search(col, "pxc bootstrap", 6, "8.4", "docs", KNOWN)
    assert set(ids(out)) == {"d84a", "d84b", "pmm"}


def test_auto_with_version_keeps_forum_but_penalised(col):
    # forum chunk closer than the docs chunk by less than the penalty
    rows = [
        ("docA", "alpha beta gamma delta epsilon zeta", "percona/pxc-docs", "8.4"),
        ("forumA", "alpha beta gamma delta epsilon", "percona-forums", ""),
        ("pad", "unrelated words entirely here", "percona/pxc-docs", "8.4"),
    ]
    c = _make(rows)
    q = "alpha beta gamma delta epsilon"
    raw = c.query(query_texts=[q], n_results=3)
    d = dict(zip(raw["ids"][0], raw["distances"][0]))
    gap = (d["docA"] - d["forumA"]) / 2
    assert 0 < gap < 0.05, gap
    out = search(c, q, 3, "8.4", "auto", {"8.4"})
    assert ids(out).index("docA") < ids(out).index("forumA")
    assert "forumA" in ids(out)


def test_penalty_env_invalid_falls_back(col, monkeypatch):
    monkeypatch.setenv("COMMUNITY_PENALTY", "abc")
    assert retrieval._community_penalty() == 0.05
    monkeypatch.setenv("COMMUNITY_PENALTY", "0.08")
    assert retrieval._community_penalty() == 0.08


def test_source_community_ignores_version(col):
    out = search(col, "pxc bootstrap", 6, "8.4", "community", KNOWN)
    assert set(ids(out)) == {"f1", "f2"}


def test_source_all_matches_previous_behaviour(col):
    q = "pxc bootstrap first node"
    old = col.query(query_texts=[q], n_results=6, where=version_where("8.4"))
    expected = [c.id for c in collapse_by_page(
        [Candidate(id=i, text="", meta=m) for i, m in
         zip(old["ids"][0], old["metadatas"][0])], 6)]
    out = search(col, q, 6, "8.4", "all", KNOWN)
    assert ids(out) == expected


def test_unindexed_version_returns_community_and_note(col):
    out = search(col, "pxc bootstrap", 6, "9.9", "auto", KNOWN)
    assert {"f1", "f2"} <= set(ids(out))
    text = format_search_markdown(
        "pxc bootstrap", to_chroma_shape(out), "9.9", lambda: {},
        known_versions=KNOWN)
    assert "No docs are indexed for version 9.9; showing community results." in text
    plain = format_search_markdown(
        "pxc bootstrap", to_chroma_shape(out), "8.4", lambda: {},
        known_versions=KNOWN)
    assert "No docs are indexed" not in plain


def test_auto_returns_at_most_top_k(col):
    assert len(search(col, "pxc", 3, None, "auto", KNOWN)) == 3


def test_to_chroma_shape(col):
    out = search(col, "pxc bootstrap", 4, None, "auto", KNOWN)
    shape = to_chroma_shape(out)
    assert set(shape) == {"ids", "documents", "metadatas", "distances"}
    assert all(len(v) == 1 and len(v[0]) == len(out) for v in shape.values())


def _cand(i, page):
    meta = {"page_url": page} if page is not None else {}
    return Candidate(id=i, text="", meta=meta)


def test_overfetch_constants():
    assert (OVERFETCH_FACTOR, OVERFETCH_CAP) == (3, 60)


def test_collapse_keeps_best_per_page():
    cands = [_cand("a1", "A"), _cand("a2", "A"), _cand("b1", "B"),
             _cand("a3", "A")]
    assert ids(collapse_by_page(cands, 10)) == ["a1", "b1"]


def test_collapse_returns_fewer_when_pages_run_out():
    cands = [_cand(f"a{i}", "A") for i in range(3)] + [
        _cand(f"b{i}", "B") for i in range(2)]
    assert ids(collapse_by_page(cands, 5)) == ["a0", "b0"]


def test_collapse_truncates_to_top_k():
    cands = [_cand(f"p{i}", f"P{i}") for i in range(5)]
    assert ids(collapse_by_page(cands, 2)) == ["p0", "p1"]


def test_collapse_never_merges_missing_page_url():
    cands = [_cand("x1", None), _cand("x2", ""), _cand("x3", None),
             _cand("a1", "A")]
    assert ids(collapse_by_page(cands, 10)) == ["x1", "x2", "x3", "a1"]


def test_collapse_merges_posts_of_one_forum_thread():
    def forum(cid, url):
        return Candidate(id=cid, text="", meta={
            "page_url": url, "source_repo": "percona-forums"})
    t = "https://forums.percona.com/t/pt-table-checksum-chunk/2596"
    cands = [forum("p3", f"{t}/3"), forum("p2", f"{t}/2"),
             forum("o1", "https://forums.percona.com/t/other/77/1"),
             forum("p1", f"{t}/1")]
    out = collapse_by_page(cands, 10)
    assert ids(out) == ["p3", "o1"]
    assert out[0].meta["page_url"] == f"{t}/3"  # best post's URL is shown


def test_collapse_keeps_docs_urls_ending_in_numbers():
    cands = [Candidate(id=i, text="", meta={
        "page_url": f"https://example.com/t/x/1/{i}", "source_repo": "r"})
        for i in ("1", "2")]
    assert ids(collapse_by_page(cands, 10)) == ["1", "2"]


@pytest.mark.parametrize("source", ["auto", "docs", "community", "all"])
def test_search_returns_distinct_pages(source):
    rows = [(f"g{i}", "pxc galera bootstrap node", "percona/pxc-docs", "8.4",
             "galera") for i in range(4)]
    rows += [("o1", "pxc galera bootstrap other", "percona/pxc-docs", "8.4"),
             ("f1", "pxc galera bootstrap node", "percona-forums", "", "t1"),
             ("f2", "pxc galera bootstrap node", "percona-forums", "", "t1")]
    out = search(_make(rows), "pxc galera bootstrap node", 3, None, source,
                 KNOWN)
    urls = [c.meta["page_url"] for c in out]
    assert len(urls) == len(set(urls)) > 0


def test_overfetch_reaches_past_duplicate_chunks():
    rows = [(f"g{i}", "pxc galera bootstrap node", "percona/pxc-docs", "8.4",
             "galera") for i in range(3)]
    rows += [("o1", "pxc galera bootstrap", "percona/pxc-docs", "8.4"),
             ("o2", "pxc galera", "percona/pxc-docs", "8.4")]
    out = search(_make(rows), "pxc galera bootstrap node", 3, None, "docs",
                 KNOWN)
    assert len(out) == 3
