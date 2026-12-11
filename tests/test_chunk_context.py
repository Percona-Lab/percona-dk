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


def test_site_name_prefers_mkdocs_yml(tmp_path):
    # mkdocs.yml INHERITs the base config; its own site_name wins.
    repo = _repo(tmp_path)
    (repo / "mkdocs.yml").write_text("INHERIT: mkdocs-base.yml\nsite_name: Other\n")
    assert ingest._site_name(repo) == "Other"


def test_site_name_falls_back_to_base_when_mkdocs_yml_has_none(tmp_path):
    repo = _repo(tmp_path)
    (repo / "mkdocs.yml").write_text("INHERIT: mkdocs-base.yml\n")
    assert ingest._site_name(repo).startswith("Percona Operator")


def test_context_line():
    assert ingest.context_line("Op", ["Make backup", "Before"]) == (
        "Op > Make backup > Before")
    assert ingest.context_line("", ["", "Sub"]) == "Sub"
    assert ingest.context_line("", []) == ""


MD = "# Make on-demand backup\n\nIntro.\n\n## Before you begin\n\nExport.\n"


def test_chunks_with_site_start_with_context_line():
    chunks = ingest.chunk_markdown(MD, "r", "docs/a.md", site="Op")
    before = [c for c in chunks if c["heading_hierarchy"][-1:] == ["Before you begin"]][0]
    assert before["context"] == "Op > Make on-demand backup > Before you begin"
    assert before["text"] == (
        "Op > Make on-demand backup > Before you begin\n\n"
        "## Before you begin\n\nExport.")


def test_chunks_without_site_have_no_context_line():
    # Community content and direct callers keep the plain section text.
    chunks = ingest.chunk_markdown(MD, "r", "docs/a.md")
    assert all(c["context"] == "" for c in chunks)
    assert chunks[-1]["text"] == "## Before you begin\n\nExport."


def _paras(n):
    return [f"para{i:03d} " + "x" * 300 for i in range(n)]


@pytest.mark.parametrize("chunker,src", [
    (ingest.chunk_markdown, "# Page\n\n## Big\n\n{body}\n"),
    (ingest.chunk_rst, "Page\n====\n\nBig\n---\n\n{body}\n"),
])
def test_context_line_counts_against_chunk_size(chunker, src):
    body = "\n\n".join(_paras(40))
    site = "S" * 120
    chunks = chunker(src.format(body=body), "r", "p.md", site=site)
    big = [c for c in chunks if c["heading_hierarchy"][-1:] == ["Big"]]
    assert len(big) > 1
    limit = ingest.MAX_CHUNK_CHARS + 200 + len("## Big")
    assert all(len(c["text"]) <= limit for c in big)
    # part 0 of the split is a verbatim prefix of the section
    section = src.format(body=body).split("## Big" if "##" in src else "Big\n---")[1]
    part0 = ingest.chunk_body(big[0]["text"], big[0]["context"])
    heading = "## Big" if "##" in src else "Big\n---"
    assert (heading + section).strip().startswith(part0)


def test_ids_hash_the_body_not_the_context_line():
    import hashlib
    captured = {}

    class Coll:
        def upsert(self, ids, documents, metadatas):
            captured.update(ids=ids, docs=documents, metas=metadatas)

    chunk = ingest.chunk_markdown(MD, "percona/x", "a.md", "8.4", site="Op")[-1]
    ingest._upsert_chunks(Coll(), [chunk])
    body = "## Before you begin" + chr(10) * 2 + "Export."
    key = f"percona/x:8.4:a.md:{body}#c{chunk['context']}"
    assert captured["ids"] == [hashlib.sha256(key.encode()).hexdigest()]
    assert captured["docs"][0].startswith("Op > ")
    assert captured["metas"][0]["context"] == chunk["context"]


def test_identical_sections_under_different_parents_keep_distinct_ids():
    captured = {}

    class Coll:
        def upsert(self, ids, documents, metadatas):
            captured.setdefault("ids", []).extend(ids)

    md = (
        "# Guide\n\n## Install\n\nInstall it.\n\n### Before you begin\n\nCheck the cluster.\n\n"
        "## Upgrade\n\nUpgrade it.\n\n### Before you begin\n\nCheck the cluster.\n"
    )
    chunks = ingest.chunk_markdown(md, "percona/x", "a.md", "8.4", site="Op")
    before = [c for c in chunks if c["heading_hierarchy"][-1] == "Before you begin"]
    assert len(before) == 2
    ingest._upsert_chunks(Coll(), chunks)
    assert len(captured["ids"]) == len(chunks)
    assert len(set(captured["ids"])) == len(chunks)


def test_community_chunk_ids_ignore_missing_context():
    import hashlib
    captured = {}

    class Coll:
        def upsert(self, ids, documents, metadatas):
            captured.update(ids=ids)

    chunk = {"text": "Forum answer.", "source_repo": "percona-forums", "file_path": "t/1",
             "heading_hierarchy": ["Topic"], "page_url": "https://forums.percona.com/t/1"}
    ingest._upsert_chunks(Coll(), [chunk])
    key = "percona-forums:t/1:Forum answer."
    assert captured["ids"] == [hashlib.sha256(key.encode()).hexdigest()]


def test_search_output_shows_the_breadcrumb_once():
    from percona_dk.retrieval import Candidate, to_chroma_shape
    from percona_dk.shared import format_search_markdown
    chunk = ingest.chunk_markdown(MD, "percona/x", "a.md", site="Op")[-1]
    meta = {"source_repo": "percona/x", "version": "", "file_path": "a.md",
            "heading_hierarchy": "Make on-demand backup > Before you begin",
            "page_url": "https://x/a.html", "context": chunk["context"]}
    shape = to_chroma_shape([Candidate(id="1", text=chunk["text"], meta=meta)])
    assert shape["documents"][0][0] == "## Before you begin\n\nExport."
    out = format_search_markdown("q", shape, None, lambda: {})
    assert out.count("Make on-demand backup > Before you begin") == 1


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
    real = ingest._chunk_file
    legacy = [True]
    monkeypatch.setattr(
        ingest, "_chunk_file",
        lambda slug, repo, rel, version, site: real(
            slug, repo, rel, version, None if legacy[0] else site))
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


def test_format_change_keeps_community_chunks(ingest_env):
    col = ingest_env
    repos = [("percona/k8spxc-docs", None)]
    ingest.ingest(repos)
    col.add(ids=["forum1"], documents=["forum post about backups"],
            metadatas=[{"source_repo": "percona-forums", "version": "",
                        "file_path": "t/1", "heading_hierarchy": "",
                        "page_url": "https://forums.percona.com/t/x/1/1",
                        "part": 0}])
    marker = ingest._files_marker()
    old = json.loads(marker.read_text())
    old.pop(ingest.CHUNK_FORMAT_KEY)
    marker.write_text(json.dumps(old))
    ingest.ingest(repos)
    assert col.get(ids=["forum1"])["ids"] == ["forum1"]
