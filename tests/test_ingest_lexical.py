"""Ingest mirrors every Chroma upsert/delete into lexical.db, and
--rebuild-lexical rebuilds it from the collection without re-embedding."""

import chromadb
import pytest

from percona_dk import ingest
from percona_dk.lexical import LexicalIndex, lexical_path
from test_retrieval import FakeEmbedding


@pytest.fixture
def env(tmp_path, monkeypatch):
    chroma_dir = tmp_path / "chroma"
    monkeypatch.setattr(ingest, "CHROMA_DIR", chroma_dir)
    monkeypatch.setattr(ingest, "_INTERACTIVE", False)
    monkeypatch.setattr(ingest, "_lexical_suspended", False)
    col = chromadb.EphemeralClient().get_or_create_collection(
        f"lex_{tmp_path.name}"[:60], embedding_function=FakeEmbedding(),
        metadata={"hnsw:space": "cosine"})
    return col, LexicalIndex(lexical_path(chroma_dir))


def _chunk(path, text, version="8.4"):
    return {"source_repo": "percona/psmysql-docs", "version": version,
            "file_path": path, "heading_hierarchy": ["H"],
            "page_url": f"https://x/{path}", "text": text}


def test_upsert_and_delete_are_mirrored(env):
    col, lex = env
    chunks = [_chunk("a.md", "ERROR 1205 lock wait"), _chunk("b.md", "redo log"),
              _chunk("c.md", "binlog")]
    assert ingest._upsert_chunks(col, chunks) == 3
    assert lex.count() == 3
    assert lex.search("1205", 5, "docs", "8.4")[0][0] in col.get()["ids"]
    assert ingest._delete_chunks_for_files(
        col, "percona/psmysql-docs", ["a.md"], "8.4") == 1
    assert lex.count() == 2
    assert lex.search("1205", 5, "all", None) == []
    assert ingest._delete_all_repo_chunks(col, "percona/psmysql-docs", "8.4") == 2
    assert lex.count() == 0


def test_rebuild_lexical(env, monkeypatch):
    col, lex = env
    monkeypatch.setattr(ingest, "LEXICAL_PAGE_SIZE", 2)
    ingest._upsert_chunks(col, [_chunk(f"{i}.md", f"text {i} token{i}")
                                for i in range(5)])
    lex.path.unlink()
    assert ingest.rebuild_lexical(col) == 5
    assert lex.count() == 5
    assert lex.search("token3", 5, "all", None)
    assert not list(lex.path.parent.glob("*.tmp"))


def test_new_collection_drops_stale_lexical_db(env):
    col, lex = env
    lex.upsert(["stale"], ["old chunk ERROR 1205"], [{"source_repo": "r"}])
    ingest._prepare_lexical(col, collection_exists=False)
    assert lex.exists and lex.count() == 0
    ingest._upsert_chunks(col, [_chunk("a.md", "fresh text")])
    assert lex.count() == 1
    assert lex.search("1205", 5, "all", None) == []


def test_existing_collection_builds_missing_lexical_db(env):
    col, lex = env
    ingest._upsert_chunks(col, [_chunk(f"{i}.md", f"t{i}") for i in range(3)])
    lex.path.unlink()
    ingest._prepare_lexical(col, collection_exists=True)
    assert lex.count() == 3
    # present and in step: left alone
    mtime = lex.path.stat().st_mtime_ns
    ingest._prepare_lexical(col, collection_exists=True)
    assert lex.path.stat().st_mtime_ns == mtime


def test_existing_collection_rebuilds_drifted_lexical_db(env):
    col, lex = env
    ingest._upsert_chunks(col, [_chunk(f"{i}.md", f"t{i}") for i in range(3)])
    lex.delete([col.get()["ids"][0]])  # e.g. a failed mirror write
    ingest._prepare_lexical(col, collection_exists=True)
    assert lex.count() == 3


def test_existing_collection_replaces_stray_lexical_db(env):
    # A lexical.db with rows the collection does not hold (e.g. left by a
    # test run) must not be trusted as the keyword index.
    col, lex = env
    col.add(ids=["c1", "c2"], documents=["one", "two"],
            metadatas=[{"source_repo": "r"}] * 2)
    lex.upsert(["junk"], ["## Short body"], [{"source_repo": "percona/x"}])
    ingest._prepare_lexical(col, collection_exists=True)
    assert lex.count() == 2
    assert lex.search("Short", 5, "all", None) == []


def test_failed_build_leaves_no_partial_index(env, monkeypatch):
    col, lex = env
    monkeypatch.setattr(ingest, "LEXICAL_PAGE_SIZE", 2)
    ingest._upsert_chunks(col, [_chunk(f"{i}.md", f"t{i}") for i in range(5)])
    lex.path.unlink()
    real_get = col.get
    calls = []

    class Flaky:
        def get(self, **kw):
            calls.append(kw)
            if len(calls) == 2:
                raise RuntimeError("chroma went away")
            return real_get(**kw)

    ingest._prepare_lexical(Flaky(), collection_exists=True)
    assert not lex.exists
    assert not list(lex.path.parent.glob("*.tmp"))
    # mirror writes are skipped for the rest of the run
    ingest._upsert_chunks(col, [_chunk("new.md", "new chunk")])
    assert not lex.exists
    # the next run builds it
    ingest._prepare_lexical(col, collection_exists=True)
    assert lex.count() == 6


def test_rebuild_lexical_cli_without_collection(env, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["percona-dk-ingest", "--rebuild-lexical"])
    with pytest.raises(SystemExit) as exc:
        ingest.main()
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("error: no collection") and err.count("\n") == 1


def test_delete_removes_every_part_of_a_changed_file(env):
    col, lex = env
    body = "\n\n".join(f"para{i:03d} " + "x" * 300 for i in range(20))
    chunks = ingest.chunk_markdown(
        f"## Big\n\n{body}", "percona/psmysql-docs", "big.md", "8.4")
    assert len(chunks) >= 2
    chunks.append(_chunk("other.md", "unrelated"))
    ingest._upsert_chunks(col, chunks)
    assert col.count() == lex.count() == len(chunks)
    assert ingest._delete_chunks_for_files(
        col, "percona/psmysql-docs", ["big.md"], "8.4") == len(chunks) - 1
    assert col.count() == lex.count() == 1
    assert lex.search("para001", 5, "all", None) == []


def test_lexical_path_per_collection(tmp_path):
    chroma = tmp_path / "chroma"
    assert lexical_path(chroma) == tmp_path / "lexical.db"
    assert lexical_path(chroma, "percona_docs") == tmp_path / "lexical.db"
    other = lexical_path(chroma, "percona_docs__bge")
    assert other == tmp_path / "lexical-percona_docs__bge.db"


def test_files_marker_per_collection(monkeypatch):
    from percona_dk import ingest
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    default = ingest._files_marker()
    assert default.name == ".last_ingest_files.json"
    monkeypatch.setenv("EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5")
    other = ingest._files_marker()
    assert other != default
    assert other.name == ".last_ingest_files-percona_docs__baai_bge_small_en_v1_5.json"
