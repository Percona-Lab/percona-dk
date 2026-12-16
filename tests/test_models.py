"""Pluggable embedding model and reranker: names, errors, rerank order.
No fastembed and no network: everything model-related is monkeypatched."""

import sys

import pytest

from percona_dk import models, retrieval
from percona_dk.retrieval import Candidate


def test_collection_name_default(monkeypatch):
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    assert models.collection_name() == "percona_docs"
    assert models.embedding_function() is None


def test_collection_name_model(monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5")
    assert models.collection_name() == "percona_docs__baai_bge_small_en_v1_5"


def test_missing_extra_message(monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5")
    monkeypatch.setitem(sys.modules, "fastembed", None)  # import -> ImportError
    with pytest.raises(RuntimeError) as e:
        models.embedding_function()
    assert str(e.value) == (
        "EMBEDDING_MODEL=BAAI/bge-small-en-v1.5 needs the 'quality' extra: "
        "pip install 'percona-dk[quality]'")


def _cands(n):
    return [Candidate(id=f"c{i}", text=f"t{i}", meta={}) for i in range(n)]


def test_rerank_identity_when_none(monkeypatch):
    monkeypatch.delenv("RERANKER", raising=False)
    cands = _cands(5)
    assert models.rerank("q", cands, 3) == cands


def test_rerank_orders_by_scorer(monkeypatch):
    monkeypatch.setenv("RERANKER", "some/cross-encoder")
    monkeypatch.setenv("RERANK_CANDIDATES", "3")
    # score = last digit of the text, so c2 > c1 > c0 within the head
    monkeypatch.setattr(models, "_score",
                        lambda q, texts: [float(t[-1]) for t in texts])
    out = models.rerank("q", _cands(5), 2)
    assert [c.id for c in out] == ["c2", "c1", "c0", "c3", "c4"]


def test_rerank_missing_extra_message(monkeypatch):
    monkeypatch.setenv("RERANKER", "some/cross-encoder")
    monkeypatch.setitem(sys.modules, "fastembed", None)
    monkeypatch.setattr(models, "_reranker_model", None)
    with pytest.raises(RuntimeError, match=r"RERANKER=some/cross-encoder needs"):
        models._reranker("some/cross-encoder")


def test_search_applies_rerank_before_collapse(monkeypatch):
    """retrieval.search reorders by the reranker, then collapses by page."""
    monkeypatch.setenv("RERANKER", "x")
    monkeypatch.setattr(models, "_score",
                        lambda q, texts: [float(t[-1]) for t in texts])
    found = [Candidate(id=f"c{i}", text=f"t{i}", meta={"page_url": f"p{i % 2}"})
             for i in range(4)]
    out = retrieval._finish(found, "q", 2)
    assert [c.id for c in out] == ["c3", "c2"]


@pytest.fixture
def _reset_rerank(monkeypatch):
    monkeypatch.setattr(models, "_reranker_retry_at", 0.0)
    monkeypatch.setattr(models, "_reranker_model", None)


def test_rerank_failure_returns_input_and_backs_off(monkeypatch, _reset_rerank):
    monkeypatch.setenv("RERANKER", "x")
    calls = []

    def boom(q, texts):
        calls.append(1)
        raise OSError("download failed")

    monkeypatch.setattr(models, "_score", boom)
    cands = _cands(4)
    assert models.rerank("q", cands, 2) == cands
    assert models.rerank("q", cands, 2) == cands
    assert len(calls) == 1  # second call skipped within the backoff


def test_preload_failure_only_logs(monkeypatch, _reset_rerank):
    monkeypatch.setenv("RERANKER", "x")
    monkeypatch.setitem(sys.modules, "fastembed", None)
    models.preload_reranker()  # must not raise
    monkeypatch.setenv("RERANKER", "none")
    models.preload_reranker()


def test_concurrent_first_calls_load_once(monkeypatch, _reset_rerank):
    import threading
    import time
    import types

    loads = []

    class FakeEncoder:
        def __init__(self, model_name):
            loads.append(model_name)
            time.sleep(0.05)

        def rerank(self, q, texts):
            return [1.0] * len(texts)

    mod = types.ModuleType("fastembed.rerank.cross_encoder")
    mod.TextCrossEncoder = FakeEncoder
    for name in ("fastembed", "fastembed.rerank"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "fastembed.rerank.cross_encoder", mod)
    monkeypatch.setenv("RERANKER", "x")
    ts = [threading.Thread(target=models._score, args=("q", ["a"]))
          for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert loads == ["x"]
