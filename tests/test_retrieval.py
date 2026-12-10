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
    Candidate,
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


def _meta(repo, version, path):
    return {"source_repo": repo, "version": version, "file_path": path,
            "heading_hierarchy": "H", "page_url": f"https://x/{path}"}


def _make(rows):
    client = chromadb.EphemeralClient()
    col = client.create_collection(
        f"c{next(_counter)}_{id(rows)}",
        embedding_function=FakeEmbedding(),
        metadata={"hnsw:space": "cosine"},
    )
    col.add(ids=[r[0] for r in rows], documents=[r[1] for r in rows],
            metadatas=[_meta(r[2], r[3], r[0]) for r in rows])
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
    out = search(col, q, 6, "8.4", "all", KNOWN)
    assert ids(out) == old["ids"][0]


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
