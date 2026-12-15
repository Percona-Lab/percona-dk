"""Isolate every test from the developer's data directory and environment.

- DATA_DIR / CHROMA_DIR (and the paths derived from them) of ingest, the
  MCP server and the REST server point at a per-test tmp dir, so no test
  writes a keyword index, marker or feedback file into the real data dir.
  test_api.py and test_verify_ingestion.py are exempt: they are opt-in
  smoke tests against a real ingested index.
- Search tuning env vars (a developer `.env` is loaded at import) are
  cleared, so tests see the defaults.
- Module-level caches and once-only warning flags are reset.
"""

import pytest

from percona_dk import (community, ingest, limits, mcp_server, models, ratelimit,
                        retrieval, server)

REAL_INDEX_TESTS = {"test_api.py", "test_verify_ingestion.py"}

SEARCH_ENV = ("HYBRID", "COMMUNITY_PENALTY", "COMMUNITY_RRF_WEIGHT",
              "RERANKER", "RERANK_CANDIDATES", "EMBEDDING_MODEL")

# Module attribute -> path under the tmp data dir.
_DATA_PATHS = {
    "DATA_DIR": "",
    "CHROMA_DIR": "chroma",
    "REPOS_DIR": "repos",
    "LAST_INGEST_FILE": ".last_ingest",
    "FEEDBACK_FILE": "feedback.jsonl",
    "STATE_FILE": ".last_ingest_community.json",
}


@pytest.fixture(autouse=True)
def _isolate(request, tmp_path_factory, monkeypatch):
    for name in SEARCH_ENV:
        monkeypatch.delenv(name, raising=False)

    for flag in ("_penalty_warned", "_rrf_weight_warned",
                 "_lexical_missing_warned", "_hybrid_warned"):
        monkeypatch.setattr(retrieval, flag, False)
    monkeypatch.setattr(limits, "_pool", None)
    monkeypatch.delenv("DK_CLIENT_RATE_PER_MIN", raising=False)
    monkeypatch.setattr(ratelimit, "_search", None)
    monkeypatch.setattr(ratelimit, "_feedback", None)
    monkeypatch.setattr(models, "_reranker_model", None)
    monkeypatch.setattr(models, "_reranker_retry_at", 0.0)
    monkeypatch.setattr(ingest, "_lexical_suspended", False)
    for mod in (mcp_server, server):
        monkeypatch.setattr(mod, "_lexical", None)
        monkeypatch.setattr(mod, "_repo_versions_cache", None)
        monkeypatch.setattr(mod, "_indexed_repos_cache", None)

    if request.node.path.name in REAL_INDEX_TESTS:
        return
    data = tmp_path_factory.mktemp("data")
    for mod in (ingest, community, mcp_server, server):
        monkeypatch.setattr(mod, "_collection", None, raising=False)
        for attr, rel in _DATA_PATHS.items():
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, data / rel if rel else data)
