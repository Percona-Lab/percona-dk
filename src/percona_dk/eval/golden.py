"""Golden question set: loading and URL matching."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args
from urllib.parse import urlparse

Kind = Literal["howto", "reference", "error", "option", "release"]
KINDS = set(get_args(Kind))


@dataclass(frozen=True)
class GoldenItem:
    id: str
    query: str
    version: str | None
    repo: str
    kind: Kind
    expected: list[str]


def _normalize(url_or_path: str) -> str:
    path = urlparse(url_or_path.strip()).path or "/"
    for suffix in (".html", ".md"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    if path.endswith("/index"):
        path = path[: -len("index")]
    return path.rstrip("/") or "/"


def url_matches(result_url: str, expected_path: str) -> bool:
    """Compare URL paths only, tolerant of host, suffix and index forms."""
    return _normalize(result_url) == _normalize(expected_path)


def _parse_row(row: object) -> GoldenItem:
    if not isinstance(row, dict):
        raise ValueError("row is not a JSON object")
    missing = [k for k in ("id", "query", "repo", "kind", "expected") if k not in row]
    if missing:
        raise ValueError(f"missing field(s): {', '.join(missing)}")
    if row["kind"] not in KINDS:
        raise ValueError(f"bad kind {row['kind']!r}")
    expected = row["expected"]
    if (
        not isinstance(expected, list)
        or not expected
        or not all(isinstance(e, str) and e.startswith("/") for e in expected)
    ):
        raise ValueError("expected must be a non-empty list of URL paths")
    version = row.get("version")
    if version is not None and not isinstance(version, str):
        raise ValueError("version must be a string or null")
    return GoldenItem(
        id=str(row["id"]),
        query=str(row["query"]),
        version=version,
        repo=str(row["repo"]),
        kind=row["kind"],
        expected=list(expected),
    )


def load_golden(path: Path, only_repos: set[str] | None = None) -> list[GoldenItem]:
    items: list[GoldenItem] = []
    seen: set[str] = set()
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                item = _parse_row(json.loads(line))
                if item.id in seen:
                    raise ValueError(f"duplicate id {item.id!r}")
            except (ValueError, TypeError) as exc:
                raise ValueError(f"{path}: line {lineno}: {exc}") from exc
            seen.add(item.id)
            if only_repos is None or item.repo in only_repos:
                items.append(item)
    return items
