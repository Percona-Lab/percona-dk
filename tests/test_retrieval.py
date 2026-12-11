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
    no_docs_note,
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
    assert retrieval._community_penalty() == 0.08
    monkeypatch.setenv("COMMUNITY_PENALTY", "0.05")
    assert retrieval._community_penalty() == 0.05


@pytest.mark.parametrize("raw", ["nan", "inf", "-0.1"])
def test_penalty_env_non_finite_or_negative_falls_back(monkeypatch, raw):
    monkeypatch.setenv("COMMUNITY_PENALTY", raw)
    assert retrieval._community_penalty() == retrieval.DEFAULT_COMMUNITY_PENALTY


def test_default_penalty_is_008(monkeypatch):
    monkeypatch.delenv("COMMUNITY_PENALTY", raising=False)
    assert retrieval.DEFAULT_COMMUNITY_PENALTY == 0.08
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
    metas = [c.meta for c in out]
    text = format_search_markdown(
        "pxc bootstrap", to_chroma_shape(out), "9.9", lambda: {},
        note=no_docs_note("9.9", "auto", KNOWN, metas))
    assert text.startswith(
        "No docs are indexed for version 9.9; showing unversioned docs "
        "and community results.")
    assert no_docs_note("8.4", "auto", KNOWN, metas) is None


def test_no_docs_note_wording_per_source():
    assert no_docs_note("9.9", "docs", KNOWN, []) == (
        "No docs are indexed for version 9.9; showing unversioned docs only.")
    assert "community results" in no_docs_note("9.9", "all", KNOWN, [])
    assert no_docs_note("9.9", "community", KNOWN, []) is None
    assert no_docs_note(None, "auto", KNOWN, []) is None


def test_no_docs_note_skipped_without_versions_map():
    # An empty map means "could not tell" (no index yet, scan failed).
    assert no_docs_note("8.4", "auto", set(), []) is None


def test_no_docs_note_skipped_for_single_branch_product_docs():
    pmm = {"source_repo": "percona/pmm", "version": "", "page_url":
           "https://docs.percona.com/percona-monitoring-and-management/3/"
           "install.html"}
    forum = {"source_repo": "percona-forums", "version": "",
             "page_url": "https://forums.percona.com/t/pmm/3/1"}
    assert no_docs_note("3", "auto", KNOWN, [pmm]) is None
    assert no_docs_note("3", "docs", KNOWN, [pmm]) is None
    # A forum URL that happens to contain /3/ is not docs for version 3.
    assert no_docs_note("3", "auto", KNOWN, [forum]) is not None


def test_note_rendered_on_empty_results():
    empty = to_chroma_shape([])
    note = no_docs_note("9.9", "docs", KNOWN, [])
    text = format_search_markdown("q", empty, "9.9", lambda: {}, note=note)
    assert text.startswith(note + "\n\nNo results found")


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


# --- hybrid (dense + FTS5 keyword) ------------------------------------------

def _dim(word):
    return int(hashlib.md5(word.encode()).hexdigest(), 16) % 16


def _colliders(target, count):
    """Words that FakeEmbedding maps to the same dimension as `target`, so
    they look identical to it in vector space but differ as keywords."""
    out = []
    for i in itertools.count():
        w = f"zz{i}"
        if _dim(w) == _dim(target):
            out.append(w)
            if len(out) == count:
                return out


def _lexical(tmp_path, rows):
    from percona_dk.lexical import LexicalIndex
    idx = LexicalIndex(tmp_path / "lexical.db")
    idx.upsert([r[0] for r in rows], [r[1] for r in rows],
               [_meta(r[2], r[3], r[0]) for r in rows])
    return idx


def _error_rows():
    e_words = _colliders("error", 12)
    n_words = _colliders("1205", 12)
    rows = [(f"noise{i}", f"{e_words[i]} {n_words[i]}", "percona/psmysql-docs",
             "8.4") for i in range(12)]
    filler = ("lock wait timeout exceeded try restarting transaction "
              "deadlock rollback innodb row locks held by another session")
    rows.append(("err", f"ERROR 1205 (HY000): {filler}",
                 "percona/psmysql-docs", "8.4"))
    return rows


def test_hybrid_finds_exact_string_dense_misses(tmp_path, monkeypatch):
    rows = _error_rows()
    col = _make(rows)
    lex = _lexical(tmp_path, rows)
    q = "ERROR 1205"
    dense = col.query(query_texts=[q], n_results=len(rows))["ids"][0]
    assert dense[-1] == "err"  # precondition: dense ranks it last
    monkeypatch.setenv("HYBRID", "false")
    assert "err" not in ids(search(col, q, 3, None, "auto", KNOWN, lexical=lex))
    monkeypatch.setenv("HYBRID", "true")
    out = search(col, q, 3, None, "auto", KNOWN, lexical=lex)
    assert "err" in ids(out)
    # displayed relevance stays the real cosine distance
    real = dict(zip(dense, col.query(query_texts=[q],
                                     n_results=len(rows))["distances"][0]))
    for c in out:
        assert c.distance == pytest.approx(real[c.id])


def test_missing_lexical_db_falls_back(tmp_path, monkeypatch, caplog):
    from percona_dk.lexical import LexicalIndex
    monkeypatch.setattr(retrieval, "_lexical_missing_warned", False)
    monkeypatch.setenv("HYBRID", "true")
    col = _make(ROWS)
    lex = LexicalIndex(tmp_path / "lexical.db")
    q = "pxc bootstrap first node"
    with caplog.at_level("WARNING", logger="percona_dk.retrieval"):
        a = search(col, q, 4, None, "auto", KNOWN, lexical=lex)
        b = search(col, q, 4, "8.4", "docs", KNOWN, lexical=lex)
    assert ids(a) == ids(search(col, q, 4, None, "auto", KNOWN))
    assert ids(b) == ids(search(col, q, 4, "8.4", "docs", KNOWN))
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1


def test_lexical_ids_missing_from_chroma_are_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv("HYBRID", "true")
    col = _make(ROWS)
    lex = _lexical(tmp_path, ROWS + [
        ("ghost", "pxc bootstrap ERROR 1205", "percona/pxc-docs", "8.4")])
    for source in ("auto", "docs", "all"):
        out = search(col, "pxc bootstrap ERROR 1205", 6, None, source, KNOWN,
                     lexical=lex)
        assert "ghost" not in ids(out)
        assert out


def test_hybrid_respects_source_and_version(tmp_path, monkeypatch):
    monkeypatch.setenv("HYBRID", "true")
    col = _make(ROWS)
    lex = _lexical(tmp_path, ROWS)
    out = search(col, "pxc bootstrap", 6, "8.4", "docs", KNOWN, lexical=lex)
    assert set(ids(out)) == {"d84a", "d84b", "pmm"}
    out = search(col, "pxc bootstrap", 6, "8.4", "community", KNOWN,
                 lexical=lex)
    assert set(ids(out)) == {"f1", "f2"}


def test_hybrid_sqlite_error_falls_back(tmp_path, monkeypatch, caplog):
    import sqlite3
    monkeypatch.setenv("HYBRID", "true")
    col = _make(ROWS)
    lex = _lexical(tmp_path, ROWS)

    def boom(*a, **k):
        raise sqlite3.DatabaseError("corrupt")

    monkeypatch.setattr(lex, "search", boom)
    q = "pxc bootstrap first node"
    with caplog.at_level("WARNING", logger="percona_dk.retrieval"):
        out = search(col, q, 4, None, "auto", KNOWN, lexical=lex)
    assert ids(out) == ids(search(col, q, 4, None, "auto", KNOWN))
    assert any("corrupt" in r.getMessage() for r in caplog.records)


def test_community_rrf_weight_env(monkeypatch):
    monkeypatch.setattr(retrieval, "_rrf_weight_warned", False)
    monkeypatch.delenv("COMMUNITY_RRF_WEIGHT", raising=False)
    assert retrieval._community_rrf_weight() == 0.7
    monkeypatch.setenv("COMMUNITY_RRF_WEIGHT", "0.4")
    assert retrieval._community_rrf_weight() == 0.4
    for bad in ("abc", "nan", "inf", "-1"):
        monkeypatch.setenv("COMMUNITY_RRF_WEIGHT", bad)
        assert retrieval._community_rrf_weight() == 0.7


def test_hybrid_flag_values(monkeypatch):
    for v, want in (("1", True), ("true", True), ("YES", True), ("on", True),
                    ("false", False), ("0", False), ("off", False),
                    ("No", False), ("OFF", False)):
        monkeypatch.setenv("HYBRID", v)
        assert retrieval._hybrid_enabled() is want


def test_hybrid_on_by_default(monkeypatch):
    monkeypatch.delenv("HYBRID", raising=False)
    assert retrieval._hybrid_enabled() is True


def test_hybrid_unrecognised_value_keeps_default_and_warns_once(
        monkeypatch, caplog):
    monkeypatch.setattr(retrieval, "_hybrid_warned", False)
    monkeypatch.setenv("HYBRID", "bogus")
    with caplog.at_level("WARNING", logger="percona_dk.retrieval"):
        assert retrieval._hybrid_enabled() is True
        assert retrieval._hybrid_enabled() is True
    warnings = [r for r in caplog.records if "HYBRID" in r.getMessage()]
    assert len(warnings) == 1


def _forum_exact_rows():
    rows = [("forum1", "alpha beta gamma delta", "percona-forums", "")]
    rows += [(f"d{i}", f"alpha filler{i} words{i} more{i} text{i}",
              "percona/pxc-docs", "8.4") for i in range(8)]
    return rows


@pytest.mark.parametrize("source", ["auto", "docs"])
@pytest.mark.parametrize("query", ["??", "--", '"""'])
def test_hybrid_without_keyword_tokens_is_dense_only(tmp_path, monkeypatch,
                                                     source, query):
    rows = _forum_exact_rows()
    col = _make(rows)
    lex = _lexical(tmp_path, rows)
    monkeypatch.setenv("HYBRID", "false")
    dense = ids(search(col, query, 4, None, source, KNOWN, lexical=lex))
    monkeypatch.setenv("HYBRID", "true")
    assert ids(search(col, query, 4, None, source, KNOWN, lexical=lex)) == dense


@pytest.mark.parametrize("source", ["auto", "docs"])
def test_hybrid_without_keyword_hits_is_dense_only(tmp_path, monkeypatch,
                                                   source):
    # Exact-match forum chunk (distance 0) plus weak docs chunks: with no
    # keyword hits, auto must keep Task 4's distance-plus-penalty merge.
    rows = _forum_exact_rows()
    col = _make(rows)
    lex = _lexical(tmp_path, [("other", "unrelated", "percona/pxc-docs", "8.4")])
    q = "alpha beta gamma delta"
    monkeypatch.setenv("HYBRID", "false")
    dense = ids(search(col, q, 4, None, source, KNOWN, lexical=lex))
    if source == "auto":
        assert dense[0] == "forum1"
    monkeypatch.setenv("HYBRID", "true")
    assert ids(search(col, q, 4, None, source, KNOWN, lexical=lex)) == dense


@pytest.mark.parametrize("source", ["auto", "docs"])
def test_hybrid_long_query(tmp_path, monkeypatch, source):
    rows = _forum_exact_rows()
    col = _make(rows)
    lex = _lexical(tmp_path, rows)
    monkeypatch.setenv("HYBRID", "true")
    junk = ('?? -- """ ' * 300)[:2000]
    monkeypatch.setenv("HYBRID", "false")
    dense = ids(search(col, junk, 4, None, source, KNOWN, lexical=lex))
    monkeypatch.setenv("HYBRID", "true")
    assert ids(search(col, junk, 4, None, source, KNOWN, lexical=lex)) == dense
    words = ("alpha filler3 AND OR NOT NEAR * ^ : " * 100)[:2000]
    assert len(words) == 2000
    out = search(col, words, 4, None, source, KNOWN, lexical=lex)
    assert 0 < len(out) <= 4


def test_hybrid_embeds_query_once(tmp_path, monkeypatch):
    rows = _error_rows()
    col = _make(rows)
    lex = _lexical(tmp_path, rows)
    monkeypatch.setenv("HYBRID", "true")
    calls = []
    orig = FakeEmbedding.__call__

    def counting(self, input):
        calls.append(list(input))
        return orig(self, input)

    monkeypatch.setattr(FakeEmbedding, "__call__", counting)
    out = search(col, "ERROR 1205", 3, None, "auto", KNOWN, lexical=lex)
    assert "err" in ids(out)
    assert calls == [["ERROR 1205"]]
