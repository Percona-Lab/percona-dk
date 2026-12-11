"""Release-notes pages rank below other docs unless the query asks about
releases. Old release notes repeat the product name in every intro and
otherwise outrank the how-to pages of the same product."""

import pytest

from percona_dk import retrieval
from percona_dk.retrieval import (
    is_release_notes,
    release_notes_penalty,
    search,
    wants_release_notes,
)
from test_retrieval import KNOWN, _lexical, _make, ids


@pytest.mark.parametrize("path", [
    "docs/ReleaseNotes/Kubernetes-Operator-for-PXC-RN1.3.0.md",
    "docs/RN/Kubernetes-Operator-for-PSMONGODB-RN1.23.0.md",
    "docs/release-notes/8.4.11-12.md",
    "docs/release_notes/index.md",
    "docs/release-notes.md",
    "docs/release_notes.rst",
    "documentation/docs/release-notes/3.2.0.md",
    "docs/release-notes/8.0/8.0.9.md",
    "CHANGELOG.md",
])
def test_release_notes_paths(path):
    assert is_release_notes({"source_repo": "percona/x", "file_path": path})


@pytest.mark.parametrize("path", [
    "docs/backups-ondemand.md",
    "docs/percona-release.md",
    "docs/upgrade.md",
    "docs/whats-new-mysql-9.md",
    "docs/operator.md",
    "docs/RNG.md",
    "",
])
def test_other_paths_are_not_release_notes(path):
    assert not is_release_notes({"source_repo": "percona/x", "file_path": path})


def test_page_url_used_without_file_path():
    meta = {"source_repo": "percona/x",
            "page_url": "https://docs.percona.com/p/ReleaseNotes/RN1.0.0.html"}
    assert is_release_notes(meta)


def test_community_is_never_release_notes():
    meta = {"source_repo": "percona-community-blog",
            "file_path": "", "page_url": "https://percona.community/blog/release-notes/"}
    assert not is_release_notes(meta)


@pytest.mark.parametrize("query", [
    "Percona Server 9.7.4-4 release notes",
    "What was fixed in Percona Server 8.4.11-12?",
    "what's new in XtraBackup 8.4.0-8",
    "What is new in the operator?",
    "which release added cert-manager support",
    "operator 1.20.0 changes",
    "changelog for pg_tde",
    "bugs fixed in PMM 3.2",
    "what changed in 8.4",
    "changelog",
    "8.0.36 bug",
    "new features in PS 8.4",
    "deprecated in 8.4",
    "removed in 8.4",
    "which version introduced clone SST",
    "operator v1.20.0 changes",
])
def test_release_queries(query):
    assert wants_release_notes(query)


@pytest.mark.parametrize("query", [
    "take an on-demand backup of Percona XtraDB Cluster on Kubernetes",
    "which Custom Resource option controls the number of HAProxy pods?",
    "upgrade PostgreSQL to the next major version using the operator",
    "configure binlog in Percona Server 8.4",
    "ERROR 1205 (HY000): Lock wait timeout exceeded",
    "install percona-release on Ubuntu",
    "how to release a backup lock",
    "release the GTID",
    "apply changes to the custom resource",
    "fixed-size buffer",
    "connect to 10.0.0.1",
])
def test_other_queries(query):
    assert not wants_release_notes(query)


def test_penalty_env(monkeypatch):
    assert release_notes_penalty() == retrieval.DEFAULT_RELEASE_NOTES_PENALTY
    monkeypatch.setenv("RELEASE_NOTES_PENALTY", "0")
    assert release_notes_penalty() == 0.0
    monkeypatch.setenv("RELEASE_NOTES_PENALTY", "0.5")
    assert release_notes_penalty() == 0.5


@pytest.mark.parametrize("raw", ["abc", "nan", "-0.1", "1.5", "inf"])
def test_penalty_env_invalid_falls_back(monkeypatch, raw):
    monkeypatch.setenv("RELEASE_NOTES_PENALTY", raw)
    assert release_notes_penalty() == retrieval.DEFAULT_RELEASE_NOTES_PENALTY


TEXT = "make an on demand backup of the cluster with the operator"
RN_ROWS = [
    # Release note first: with equal text it would win ties.
    ("docs/ReleaseNotes/RN1.0.0.md", TEXT, "percona/k8spxc-docs", ""),
    ("docs/backups-ondemand.md", TEXT, "percona/k8spxc-docs", ""),
    ("docs/pad.md", "unrelated words entirely here", "percona/k8spxc-docs", ""),
]


@pytest.mark.parametrize("hybrid", ["false", "true"])
def test_release_notes_rank_below_equal_howto(tmp_path, monkeypatch, hybrid):
    monkeypatch.setenv("HYBRID", hybrid)
    col = _make(RN_ROWS)
    lex = _lexical(tmp_path, RN_ROWS)
    out = ids(search(col, TEXT, 3, None, "auto", KNOWN, lexical=lex))
    assert out.index("docs/backups-ondemand.md") < out.index(
        "docs/ReleaseNotes/RN1.0.0.md")


@pytest.mark.parametrize("hybrid", ["false", "true"])
def test_release_query_keeps_release_notes(tmp_path, monkeypatch, hybrid):
    monkeypatch.setenv("HYBRID", hybrid)
    rows = [(RN_ROWS[0][0], TEXT + " release notes", *RN_ROWS[0][2:]),
            (RN_ROWS[1][0], TEXT, *RN_ROWS[1][2:]), RN_ROWS[2]]
    col = _make(rows)
    lex = _lexical(tmp_path, rows)
    q = TEXT + " release notes"
    out = ids(search(col, q, 3, None, "auto", KNOWN, lexical=lex))
    assert out[0] == "docs/ReleaseNotes/RN1.0.0.md"


def test_penalty_zero_disables(monkeypatch):
    monkeypatch.setenv("HYBRID", "false")
    monkeypatch.setenv("RELEASE_NOTES_PENALTY", "0")
    col = _make(RN_ROWS)
    out = search(col, TEXT, 3, None, "docs", KNOWN)
    scores = {c.id: c.rank_score for c in out}
    assert scores["docs/ReleaseNotes/RN1.0.0.md"] == pytest.approx(
        scores["docs/backups-ondemand.md"])


def test_demotion_keeps_distance(monkeypatch):
    monkeypatch.setenv("HYBRID", "false")
    col = _make(RN_ROWS)
    out = {c.id: c for c in search(col, TEXT, 3, None, "docs", KNOWN)}
    rn, howto = out["docs/ReleaseNotes/RN1.0.0.md"], out["docs/backups-ondemand.md"]
    assert rn.distance == pytest.approx(howto.distance)
    assert rn.rank_score < howto.rank_score


@pytest.mark.parametrize("query,path,expected", [
    ("What was fixed in Percona Server 8.4.11-12?",
     "docs/release-notes/8.4.11-12.md", True),
    ("What was fixed in Percona Server 8.4.11-12?",
     "docs/release-notes-ps-8.4.11-12.md", True),
    ("What was fixed in Percona Server 8.4.11-12?",
     "docs/release-notes/8.4.11-11.md", False),
    ("Percona Server 8.4.11-1 release notes",
     "docs/release-notes/8.4.11-12.md", False),
    ("operator 1.20.0 changes",
     "docs/ReleaseNotes/Kubernetes-Operator-for-PXC-RN1.20.0.md", True),
    ("operator 1.20.0 changes",
     "docs/ReleaseNotes/Kubernetes-Operator-for-PXC-RN1.20.01.md", False),
    ("what's new in XtraBackup 8.4.0-8", "docs/backup-8.4.0-8.md", False),
    # x.y.z without a build matches every build of it; a "v" is ignored
    ("8.0.36 bug", "docs/release-notes/8.0/8.0.36-28.md", True),
    ("PS 8.4.11 release notes", "docs/release-notes/8.4.11-12.md", True),
    ("PS 8.4.1 release notes", "docs/release-notes/8.4.11-12.md", False),
    ("PS 8.4.1 release notes", "docs/release-notes/8.4.1.md", True),
    ("operator v1.20.0 changes",
     "docs/ReleaseNotes/Kubernetes-Operator-for-PXC-RN1.20.0.md", True),
    ("connect to 10.0.0.1", "docs/release-notes/10.0.0.md", False),
    ("release notes", "docs/release-notes/8.4.11-12.md", False),
])
def test_names_release_version(query, path, expected):
    meta = {"source_repo": "percona/x", "file_path": path}
    assert retrieval.is_release_of_query_version(meta, query) is expected


def test_exact_version_release_notes_rank_first(monkeypatch):
    monkeypatch.setenv("HYBRID", "false")
    text = "percona server bug fixes release"
    rows = [
        ("docs/release-notes/8.4.11-11.md", text, "percona/psmysql-docs", ""),
        ("docs/release-notes/8.4.10-10.md", text, "percona/psmysql-docs", ""),
        ("docs/release-notes/8.4.11-12.md", text + " zz", "percona/psmysql-docs", ""),
    ]
    col = _make(rows)
    out = ids(search(col, "Percona Server 8.4.11-12 release notes bug fixes",
                     3, None, "docs", KNOWN))
    assert out[0] == "docs/release-notes/8.4.11-12.md"
    # precondition: without the adjustment it is not first
    monkeypatch.setenv("RELEASE_NOTES_PENALTY", "0")
    plain = ids(search(col, "Percona Server 8.4.11-12 release notes bug fixes",
                       3, None, "docs", KNOWN))
    assert plain[0] != "docs/release-notes/8.4.11-12.md"
