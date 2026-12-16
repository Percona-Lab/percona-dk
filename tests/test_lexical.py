"""SQLite FTS5 keyword index: exact strings (error codes, variable names)
that dense search misses, plus reciprocal rank fusion."""

from pathlib import Path

import pytest

from percona_dk.lexical import LexicalIndex, fts_query, lexical_path, rrf


def _meta(repo="percona/psmysql-docs", version="8.4"):
    return {"source_repo": repo, "version": version}


NOISE = [
    ("n1", "Configure the buffer pool size for your workload."),
    ("n2", "Backups with xtrabackup run online without locking tables."),
    ("n3", "Replication lag can be monitored with PMM dashboards."),
    ("n4", "Point-in-time recovery restores the binary logs in order."),
    ("n5", "Group replication needs a primary member to accept writes."),
]


@pytest.fixture
def index(tmp_path: Path) -> LexicalIndex:
    return LexicalIndex(tmp_path / "lexical.db")


def _add(index, rows, metas=None):
    index.upsert([r[0] for r in rows], [r[1] for r in rows],
                 metas or [_meta() for _ in rows])


def test_lexical_path():
    assert lexical_path(Path("/data/chroma")) == Path("/data/lexical.db")


def test_exact_error_code_found(index):
    _add(index, NOISE + [
        ("err", "ERROR 1205 (HY000): Lock wait timeout exceeded; try "
                "restarting transaction"),
    ])
    hits = index.search("ERROR 1205", 5, "all", None)
    assert hits[0][0] == "err"


def test_variable_name_token(index):
    _add(index, NOISE + [
        ("i1", "innodb innodb innodb settings for innodb tables and innodb"),
        ("i2", "The innodb engine stores innodb data."),
        ("cap", "Set innodb_redo_log_capacity to size the redo log."),
    ])
    hits = index.search("innodb_redo_log_capacity", 5, "all", None)
    assert hits[0][0] == "cap"
    assert {h[0] for h in hits} == {"cap"}


def test_fts_query_handles_junk(index):
    assert fts_query("??") is None
    assert fts_query("--") is None
    assert fts_query('"""') is None
    assert fts_query("ERROR 1205") == '"ERROR" OR "1205"'
    assert '"mysql.user"' in fts_query("grant on mysql.user")
    _add(index, NOISE)
    long_q = ("innodb AND OR NOT NEAR ( ) * ^ : \" ' " * 80)[:2000]
    assert len(long_q) == 2000
    assert isinstance(fts_query(long_q), str)
    index.search(long_q, 5, "all", None)  # does not raise
    assert index.search("??", 5, "all", None) == []


def test_upsert_then_delete(index):
    _add(index, NOISE[:3])
    assert index.count() == 3
    _add(index, NOISE[:1])  # upsert of an existing id does not duplicate
    assert index.count() == 3
    index.delete(["n1", "n2", "missing"])
    assert index.count() == 1


def test_filters(index):
    rows = [("d84", "galera bootstrap"), ("d80", "galera bootstrap"),
            ("dnone", "galera bootstrap"), ("forum", "galera bootstrap")]
    metas = [_meta(version="8.4"), _meta(version="8.0"), _meta(version=""),
             _meta(repo="percona-forums", version="")]
    _add(index, rows, metas)
    docs = {i for i, _ in index.search("galera", 10, "docs", None)}
    assert docs == {"d84", "d80", "dnone"}
    community = {i for i, _ in index.search("galera", 10, "community", None)}
    assert community == {"forum"}
    v84 = {i for i, _ in index.search("galera", 10, "docs", "8.4")}
    assert v84 == {"d84", "dnone"}
    all84 = {i for i, _ in index.search("galera", 10, "all", "8.4")}
    assert all84 == {"d84", "dnone", "forum"}


def test_missing_db(tmp_path):
    idx = LexicalIndex(tmp_path / "nope.db")
    assert not idx.exists
    assert idx.count() == 0


def test_rrf_order():
    assert rrf([["a", "b"], ["b", "c"]]) == ["b", "a", "c"]


def test_rrf_weights_and_ties():
    # equal scores keep first-seen order
    assert rrf([["a"], ["b"]]) == ["a", "b"]
    assert rrf([["a"], ["b"]], weights=[0.5, 1.0]) == ["b", "a"]
    with pytest.raises(ValueError):
        rrf([["a"]], weights=[1.0, 1.0])
