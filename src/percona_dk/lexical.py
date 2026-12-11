"""Keyword index (SQLite FTS5) kept next to the Chroma collection.

Dense search misses exact strings such as error codes ("ERROR 1205"),
option names and system variables. This index finds them by keyword; the
retrieval layer fuses both rankings with reciprocal rank fusion (`rrf`).

The index lives at `lexical_path(CHROMA_DIR)` and holds the same ids as the
collection. Ingest writes it; servers read it through a fresh read-only
connection per search so a re-ingest by another process is picked up
without a restart.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Literal

LexicalSource = Literal["docs", "community", "all"]

# Bounds the work one query can cause: a query with more distinct tokens
# than this keeps the first ones.
MAX_QUERY_TOKENS = 64

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*")

_SCHEMA = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5("
    "id UNINDEXED, text, source_repo UNINDEXED, version UNINDEXED, "
    "tokenize=\"unicode61 tokenchars '_'\")"
)


def lexical_path(chroma_dir: Path, collection: str = "percona_docs") -> Path:
    """One keyword index per collection; the default collection keeps the
    historical name `lexical.db`."""
    if collection == "percona_docs":
        return chroma_dir.parent / "lexical.db"
    return chroma_dir.parent / f"lexical-{collection}.db"


def fts_query(query: str) -> str | None:
    """FTS5 MATCH expression: every token double-quoted, joined with OR.

    Quoting makes FTS5 syntax in user input (AND, NEAR, *, ^, :) plain
    text. Error codes, variable names and dotted names stay whole tokens.
    Returns None when the query has no tokens.
    """
    tokens: list[str] = []
    seen: set[str] = set()
    for tok in _TOKEN_RE.findall(query):
        key = tok.lower()
        if key in seen:
            continue
        seen.add(key)
        tokens.append(tok)
        if len(tokens) >= MAX_QUERY_TOKENS:
            break
    if not tokens:
        return None
    return " OR ".join(f'"{t}"' for t in tokens)


def rrf_scores(
    lists: list[list[str]], k: int = 60, weights: list[float] | None = None
) -> dict[str, float]:
    """Reciprocal rank fusion scores, keyed in first-seen order."""
    if weights is None:
        weights = [1.0] * len(lists)
    if len(weights) != len(lists):
        raise ValueError("weights must match lists")
    scores: dict[str, float] = {}
    for ids, w in zip(lists, weights):
        for rank, i in enumerate(ids, 1):
            scores[i] = scores.get(i, 0.0) + w / (k + rank)
    return scores


def rrf(
    lists: list[list[str]], k: int = 60, weights: list[float] | None = None
) -> list[str]:
    """Ids ordered by fused score; ties keep first-seen order."""
    scores = rrf_scores(lists, k, weights)
    return sorted(scores, key=lambda i: -scores[i])


def _rowid(chunk_id: str) -> int:
    """Stable 63-bit rowid for an id, so upsert and delete hit the rowid
    index instead of scanning the UNINDEXED id column."""
    return int.from_bytes(hashlib.sha256(chunk_id.encode()).digest()[:8],
                          "big") >> 1


class LexicalIndex:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @property
    def exists(self) -> bool:
        return self.path.is_file()

    def _write_conn(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        conn.execute(_SCHEMA)
        return conn

    def _read_conn(self) -> sqlite3.Connection:
        uri = self.path.resolve().as_uri() + "?mode=ro"
        return sqlite3.connect(uri, uri=True)

    def upsert(self, ids: list[str], texts: list[str], metas: list[dict]) -> None:
        if not (len(ids) == len(texts) == len(metas)):
            raise ValueError("ids, texts and metas must have the same length")
        rows = [
            (_rowid(i), i, t, m.get("source_repo", "") or "",
             m.get("version", "") or "")
            for i, t, m in zip(ids, texts, metas)
        ]
        with closing(self._write_conn()) as conn, conn:
            conn.executemany("DELETE FROM chunks WHERE rowid = ?",
                             [(r[0],) for r in rows])
            conn.executemany(
                "INSERT INTO chunks(rowid, id, text, source_repo, version) "
                "VALUES (?, ?, ?, ?, ?)", rows)

    def delete(self, ids: list[str]) -> None:
        if not ids:
            return
        with closing(self._write_conn()) as conn, conn:
            conn.executemany("DELETE FROM chunks WHERE rowid = ?",
                             [(_rowid(i),) for i in ids])

    def count(self) -> int:
        if not self.exists:
            return 0
        with closing(self._read_conn()) as conn:
            return conn.execute("SELECT count(*) FROM chunks").fetchone()[0]

    def search(
        self, query: str, n: int, sources: LexicalSource, version: str | None
    ) -> list[tuple[str, float]]:
        """(id, bm25) best first. Version filter as `version_where`:
        the version or version-agnostic content."""
        match = fts_query(query)
        if match is None or n <= 0:
            return []
        # Imported here: retrieval imports this module.
        from percona_dk.retrieval import COMMUNITY_SOURCES

        sql = "SELECT id, bm25(chunks) FROM chunks WHERE chunks MATCH ?"
        params: list = [match]
        community = sorted(COMMUNITY_SOURCES)
        marks = ", ".join("?" * len(community))
        if sources == "docs":
            sql += f" AND source_repo NOT IN ({marks})"
            params += community
        elif sources == "community":
            sql += f" AND source_repo IN ({marks})"
            params += community
        elif sources != "all":
            raise ValueError(f"unknown sources {sources!r}")
        if version:
            sql += " AND (version = ? OR version = '')"
            params.append(version)
        sql += " ORDER BY bm25(chunks) LIMIT ?"
        params.append(n)
        with closing(self._read_conn()) as conn:
            return [(i, s) for i, s in conn.execute(sql, params)]
