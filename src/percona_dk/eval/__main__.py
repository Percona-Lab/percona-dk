"""CLI: python -m percona_dk.eval --golden eval/golden.jsonl --rest URL"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import requests

from percona_dk.eval.backends import McpBackend, RestBackend
from percona_dk.eval.golden import GoldenItem, load_golden
from percona_dk.eval.metrics import Hit, score

DOCS_ORIGIN = "https://docs.percona.com"


def check_urls(items: list[GoldenItem]) -> list[str]:
    """HEAD every expected URL (following redirects, as the docs site redirects some forms); return 'status url' lines for non-200s."""
    paths = sorted({p for i in items for p in i.expected})
    bad: list[str] = []
    for path in paths:
        url = DOCS_ORIGIN + path
        try:
            status = requests.head(url, timeout=30, allow_redirects=True).status_code
        except requests.RequestException as exc:
            status = type(exc).__name__
        if status != 200:
            bad.append(f"{status} {url}")
        time.sleep(0.1)
    return bad


def _parse_headers(values: list[str]) -> dict[str, str]:
    out = {}
    for v in values:
        key, sep, val = v.partition(":")
        if not sep:
            raise SystemExit(f"bad --header {v!r}, expected K:V")
        out[key.strip()] = val.strip()
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m percona_dk.eval")
    p.add_argument("--golden", required=True, type=Path)
    target = p.add_mutually_exclusive_group()
    target.add_argument("--rest", metavar="URL")
    target.add_argument("--mcp", metavar="URL")
    p.add_argument("--tool", default="search_percona_docs")
    p.add_argument("--query-arg", default="query")
    p.add_argument("--header", action="append", default=[], metavar="K:V")
    p.add_argument("--only-repos", help="comma-separated repo list")
    p.add_argument("--top-k", type=int, default=10)
    p.add_argument("--out", type=Path)
    p.add_argument("--check-urls", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    only = set(args.only_repos.split(",")) if args.only_repos else None
    items = load_golden(args.golden, only)

    if args.check_urls:
        bad = check_urls(items)
        for line in bad:
            print(line)
        print(f"checked {len({p for i in items for p in i.expected})} URLs, {len(bad)} not 200")
        return 1 if bad else 0

    if args.rest:
        backend = RestBackend(args.rest)
    elif args.mcp:
        backend = McpBackend(
            args.mcp, args.tool, args.query_arg, _parse_headers(args.header)
        )
    else:
        print("one of --rest, --mcp or --check-urls is required", file=sys.stderr)
        return 2

    runs: list[tuple[list[Hit], float]] = []
    per_item = []
    for item in items:
        start = time.perf_counter()
        try:
            hits = backend.search(item.query, item.version, args.top_k)
        except Exception as exc:  # keep going; count as a miss
            print(f"{item.id}: search failed: {exc}", file=sys.stderr)
            hits = []
        elapsed = time.perf_counter() - start
        runs.append((hits, elapsed))
        per_item.append(
            {"id": item.id, "seconds": round(elapsed, 3), "urls": [h.url for h in hits]}
        )

    report = score(items, runs)
    print(report.to_markdown())
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps({**report.to_json(), "items": per_item}, indent=2) + "\n"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
