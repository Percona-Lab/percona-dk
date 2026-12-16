"""Isolate every test from the developer's data directory and environment.

- DATA_DIR / CHROMA_DIR (and the paths derived from them) of ingest, the
  MCP server and the REST server point at a per-test tmp dir, so no test
  writes a keyword index, marker or feedback file into the real data dir.
  test_api.py and test_verify_ingestion.py are exempt: they are opt-in
  smoke tests against a real ingested index. metrics.db is the exception
  to the exemption: every test, those two included, writes it to tmp.
- The daily purge thread never starts (a sentinel marks it as running).
- Search tuning env vars (a developer `.env` is loaded at import) are
  cleared, so tests see the defaults.
- Module-level caches and once-only warning flags are reset.
"""

import pytest

from percona_dk import (community, ingest, limits, mcp_server, metrics, models,
                        privacy, ratelimit, retrieval, server)

REAL_INDEX_TESTS = {"test_api.py", "test_verify_ingestion.py"}

SEARCH_ENV = ("HYBRID", "COMMUNITY_PENALTY", "COMMUNITY_RRF_WEIGHT",
              "RERANKER", "RERANK_CANDIDATES", "EMBEDDING_MODEL")

# Public-endpoint settings: tests see the defaults unless they set them.
PUBLIC_ENV = ("DK_CLIENT_RATE_PER_MIN", "DK_MAX_CONCURRENT", "DK_SEARCH_TIMEOUT_S",
              "DK_TRUST_PROXY_HEADERS", "DK_HASH_SECRET")

# Module attribute -> path under the tmp data dir.
_DATA_PATHS = {
    "DATA_DIR": "",
    "CHROMA_DIR": "chroma",
    "REPOS_DIR": "repos",
    "LAST_INGEST_FILE": ".last_ingest",
    "FEEDBACK_FILE": "feedback.jsonl",
    "STATE_FILE": ".last_ingest_community.json",
    "METRICS_DB": "metrics.db",
}


@pytest.fixture(autouse=True)
def _isolate(request, tmp_path_factory, monkeypatch):
    for name in SEARCH_ENV + PUBLIC_ENV:
        monkeypatch.delenv(name, raising=False)

    for flag in ("_penalty_warned", "_rrf_weight_warned",
                 "_lexical_missing_warned", "_hybrid_warned"):
        monkeypatch.setattr(retrieval, flag, False)
    monkeypatch.setattr(limits, "_pool", None)
    monkeypatch.setattr(privacy, "_secret", None)
    monkeypatch.setattr(ratelimit, "_search", None)
    monkeypatch.setattr(ratelimit, "_feedback", None)
    monkeypatch.setattr(models, "_reranker_model", None)
    monkeypatch.setattr(models, "_reranker_retry_at", 0.0)
    monkeypatch.setattr(ingest, "_lexical_suspended", False)
    for mod in (mcp_server, server):
        monkeypatch.setattr(mod, "_lexical", None)
        monkeypatch.setattr(mod, "_repo_versions_cache", None)
        monkeypatch.setattr(mod, "_indexed_repos_cache", None)

    monkeypatch.setattr(metrics, "_purge_thread", object())
    metrics_dir = tmp_path_factory.mktemp("metrics")
    monkeypatch.setattr(metrics, "METRICS_DB", metrics_dir / "metrics.db")

    if request.node.path.name in REAL_INDEX_TESTS:
        return
    data = tmp_path_factory.mktemp("data")
    for mod in (ingest, community, mcp_server, server, metrics):
        monkeypatch.setattr(mod, "_collection", None, raising=False)
        for attr, rel in _DATA_PATHS.items():
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, data / rel if rel else data)
