"""Every docs chunk starts with a context line (site name and heading path)
so that a section like "## Before you begin" still says which page and
product it belongs to, for both the embedding and the keyword index."""

import json

import chromadb
import pytest

from percona_dk import ingest
from test_retrieval import FakeEmbedding


def _repo(tmp_path, site_line="site_name: Percona Operator for MySQL based on "
                              "Percona XtraDB Cluster\n",
          config="mkdocs-base.yml"):
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    if site_line is not None:
        cfg = repo / config
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(f"# comment\n{site_line}theme: material\n")
    (repo / "docs" / "backups-ondemand.md").write_text(
        "# Make on-demand backup\n\nIntro.\n\n## Before you begin\n\n"
        "Export the namespace.\n")
    return repo


@pytest.mark.parametrize("config", [
    "mkdocs-base.yml", "mkdocs.yml", "documentation/mkdocs-base.yml",
    "documentation/mkdocs.yml",
])
def test_site_name_from_mkdocs_config(tmp_path, config):
    repo = _repo(tmp_path, config=config)
    assert ingest._site_name(repo) == (
        "Percona Operator for MySQL based on Percona XtraDB Cluster")


@pytest.mark.parametrize("line,expected", [
    ('site_name: "Percona XtraBackup"\n', "Percona XtraBackup"),
    ("site_name: 'PMM Dump'  \n", "PMM Dump"),
    ("site_name:\n", ""),
    (None, ""),
])
def test_site_name_quotes_and_missing(tmp_path, line, expected):
    assert ingest._site_name(_repo(tmp_path, site_line=line)) == expected


def test_site_name_prefers_base_config(tmp_path):
    repo = _repo(tmp_path)
    (repo / "mkdocs.yml").write_text("INHERIT: mkdocs-base.yml\nsite_name: Other\n")
    assert ingest._site_name(repo).startswith("Percona Operator")


def _chunk(hierarchy, text="## Before you begin\n\nExport."):
    return {"text": text, "heading_hierarchy": hierarchy, "source_repo": "r",
            "version": "", "file_path": "docs/a.md", "page_url": "u", "part": 0}


def test_with_context_prefixes_site_and_headings():
    chunk = _chunk(["Make on-demand backup", "Before you begin"])
    out = ingest.with_context([chunk], "Percona Operator for PXC")
    assert out[0]["text"] == (
        "Percona Operator for PXC > Make on-demand backup > Before you begin"
        "\n\n## Before you begin\n\nExport.")
    assert chunk["text"].startswith("## Before")  # input not mutated
    assert out[0]["heading_hierarchy"] == chunk["heading_hierarchy"]


def test_with_context_skips_empty_parts():
    out = ingest.with_context([_chunk(["", "Sub"])], "")
    assert out[0]["text"].startswith("Sub\n\n## Before")


def test_with_context_without_site_or_headings_is_unchanged():
    chunk = _chunk([])
    assert ingest.with_context([chunk], "")[0]["text"] == chunk["text"]


def test_collect_chunks_adds_context(tmp_path):
    repo = _repo(tmp_path)
    chunks = ingest.collect_chunks("percona/k8spxc-docs", repo)
    texts = [c["text"] for c in chunks]
    assert any(t.startswith(
        "Percona Operator for MySQL based on Percona XtraDB Cluster > "
        "Make on-demand backup > Before you begin\n\n## Before you begin")
        for t in texts)


@pytest.fixture
def ingest_env(tmp_path, monkeypatch):
    col = chromadb.EphemeralClient().get_or_create_collection(
        f"ctx_{tmp_path.name}"[:60], embedding_function=FakeEmbedding(),
        metadata={"hnsw:space": "cosine"})
    repo = _repo(tmp_path)
    monkeypatch.setattr(ingest, "_INTERACTIVE", False)
    monkeypatch.setattr(ingest, "_get_collection", lambda create=False: col)
    monkeypatch.setattr(ingest, "clone_or_pull", lambda slug, branch=None: repo)
    monkeypatch.setenv("INGEST_BLOG", "false")
    monkeypatch.setenv("INGEST_FORUM", "false")
    from percona_dk import lifecycle
    monkeypatch.setattr(lifecycle, "update_lifecycle", lambda *a, **k: None)
    return col


def test_ingest_rechunks_unchanged_files_after_format_change(
        ingest_env, monkeypatch):
    col = ingest_env
    repos = [("percona/k8spxc-docs", None)]
    # An index built before the context line existed.
    real = ingest.with_context
    legacy = [True]
    monkeypatch.setattr(
        ingest, "with_context",
        lambda chunks, site: chunks if legacy[0] else real(chunks, site))
    ingest.ingest(repos)
    marker = ingest._files_marker()
    old = json.loads(marker.read_text())
    old.pop(ingest.CHUNK_FORMAT_KEY)
    marker.write_text(json.dumps(old))
    n = col.count()
    assert not any(d.startswith("Percona") for d in col.get()["documents"])

    legacy[0] = False
    ingest.ingest(repos)
    docs = col.get()["documents"]
    assert col.count() == n  # old chunks replaced, not duplicated
    assert all(d.startswith("Percona Operator") for d in docs)
    assert json.loads(marker.read_text())[ingest.CHUNK_FORMAT_KEY] == \
        ingest.CHUNK_FORMAT


def test_ingest_skips_unchanged_files_with_current_format(ingest_env, caplog):
    repos = [("percona/k8spxc-docs", None)]
    ingest.ingest(repos)
    caplog.clear()
    with caplog.at_level("INFO"):
        ingest.ingest(repos)
    assert "No changes in percona/k8spxc-docs" in caplog.text
