"""Embedding model and optional reranker, chosen by environment.

EMBEDDING_MODEL=default keeps Chroma's built-in MiniLM ONNX model and the
collection name `percona_docs`. Any other value is a fastembed model name
(e.g. BAAI/bge-small-en-v1.5) and gets its own collection, so indexes built
with different models never mix. RERANKER=none (default) or a fastembed
cross-encoder name re-scores the top RERANK_CANDIDATES search results.

fastembed is the optional 'quality' extra and is imported lazily, never at
module import time.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import TYPE_CHECKING, Any

from chromadb import Documents, EmbeddingFunction, Embeddings

if TYPE_CHECKING:
    from percona_dk.retrieval import Candidate

log = logging.getLogger(__name__)

BASE_COLLECTION = "percona_docs"
DEFAULT_RERANK_CANDIDATES = 30


def _embedding_model() -> str:
    return os.environ.get("EMBEDDING_MODEL", "default").strip() or "default"


def _reranker_name() -> str:
    name = os.environ.get("RERANKER", "none").strip()
    return "none" if name.lower() in ("", "none") else name


def collection_name() -> str:
    model = _embedding_model()
    if model == "default":
        return BASE_COLLECTION
    return f"{BASE_COLLECTION}__{re.sub(r'[^a-z0-9]', '_', model.lower())}"


def _missing_extra(var: str, value: str) -> RuntimeError:
    return RuntimeError(f"{var}={value} needs the 'quality' extra: "
                        "pip install 'percona-dk[quality]'")


class FastEmbedFunction(EmbeddingFunction[Documents]):
    """Chroma embedding function over a fastembed text model. Queries use
    the model's query variant (bge adds an instruction prefix)."""

    def __init__(self, model_name: str) -> None:
        try:
            from fastembed import TextEmbedding
        except ImportError as e:
            raise _missing_extra("EMBEDDING_MODEL", model_name) from e
        self._model_name = model_name
        self._model = TextEmbedding(model_name=model_name)
        self._lock = threading.Lock()

    def __call__(self, input: Documents) -> Embeddings:
        with self._lock:
            return [v.tolist() for v in self._model.embed(list(input))]

    def embed_query(self, input: Documents) -> Embeddings:
        with self._lock:
            return [v.tolist() for v in self._model.query_embed(list(input))]

    @staticmethod
    def name() -> str:
        return "percona_dk_fastembed"

    def get_config(self) -> dict[str, Any]:
        return {"model_name": self._model_name}

    @staticmethod
    def build_from_config(config: dict[str, Any]) -> FastEmbedFunction:
        return FastEmbedFunction(config["model_name"])

    def default_space(self):
        return "cosine"

    def supported_spaces(self):
        return ["cosine", "l2", "ip"]


def embedding_function() -> EmbeddingFunction | None:
    """None for `default` (Chroma uses its built-in MiniLM)."""
    model = _embedding_model()
    if model == "default":
        return None
    return FastEmbedFunction(model)


# ---------------------------------------------------------------------------
# Reranker
# ---------------------------------------------------------------------------

_reranker_lock = threading.Lock()
_reranker_model: tuple[str, Any] | None = None
# After a failed load or scoring call, skip the reranker until this
# monotonic time so a broken model is not retried (re-downloaded) per request.
_RERANK_BACKOFF_SECONDS = 300.0
_reranker_retry_at = 0.0


def _reranker(name: str):
    """Load the cross-encoder once; concurrent first calls load it once."""
    global _reranker_model
    with _reranker_lock:
        if _reranker_model is not None and _reranker_model[0] == name:
            return _reranker_model[1]
        try:
            from fastembed.rerank.cross_encoder import TextCrossEncoder
        except ImportError as e:
            raise _missing_extra("RERANKER", name) from e
        model = TextCrossEncoder(model_name=name)
        _reranker_model = (name, model)
        return model


def _score(query: str, texts: list[str]) -> list[float]:
    model = _reranker(_reranker_name())
    with _reranker_lock:  # onnx sessions are scored one request at a time
        return [float(s) for s in model.rerank(query, texts)]


def preload_reranker() -> None:
    """Load the reranker at server start. Never raises: on failure the
    server still starts and serves dense order."""
    global _reranker_retry_at
    name = _reranker_name()
    if name == "none":
        return
    try:
        _reranker(name)
        log.info("Reranker %s loaded", name)
    except Exception:
        _reranker_retry_at = time.monotonic() + _RERANK_BACKOFF_SECONDS
        log.warning("Reranker %s failed to load; results stay in dense order",
                    name, exc_info=True)


def _rerank_candidates() -> int:
    try:
        return max(1, int(os.environ.get("RERANK_CANDIDATES",
                                         DEFAULT_RERANK_CANDIDATES)))
    except ValueError:
        return DEFAULT_RERANK_CANDIDATES


def rerank(query: str, cands: list[Candidate], top_k: int) -> list[Candidate]:
    """Reorder the first RERANK_CANDIDATES (at least top_k) candidates by
    cross-encoder score; the rest keep their order after them. Identity when
    RERANKER=none."""
    if _reranker_name() == "none" or not cands:
        return cands
    head_n = max(_rerank_candidates(), top_k)
    head, tail = cands[:head_n], cands[head_n:]
    global _reranker_retry_at
    if time.monotonic() < _reranker_retry_at:
        return cands
    try:
        scores = _score(query, [c.text for c in head])
    except Exception:
        _reranker_retry_at = time.monotonic() + _RERANK_BACKOFF_SECONDS
        log.warning("Reranking failed; returning unreranked results",
                    exc_info=True)
        return cands
    order = sorted(range(len(head)), key=lambda i: scores[i], reverse=True)
    return [head[i] for i in order] + tail
