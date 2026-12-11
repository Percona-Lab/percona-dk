"""Product version lifecycle (latest / supported / EOL) from the docs sites.

docs.percona.com publishes `<product>/versions.json` for versioned products.
`fetch_lifecycle` reads it at the end of each ingest and stores it next to
the index; `describe_versions` joins it with the versions DK has indexed.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Literal

import requests

log = logging.getLogger(__name__)

BASE_URL = "https://docs.percona.com"
FETCH_TIMEOUT = 10

Status = Literal["latest", "supported", "eol"]


@dataclass(frozen=True)
class VersionInfo:
    version: str
    status: Status
    indexed: bool | None = False  # None: index status unknown
    note: str = ""


def lifecycle_path(chroma_dir: Path) -> Path:
    """Model-independent, so it sits next to the index, not per collection."""
    return chroma_dir.parent / "lifecycle.json"


def _status(entry: dict) -> Status:
    title = str(entry.get("title", "")).upper()
    if "EOL" in title:
        return "eol"
    if "LATEST" in title or "latest" in (entry.get("aliases") or []):
        return "latest"
    return "supported"


def parse_versions_json(data: list, indexed: Iterable[str] = ()) -> list[VersionInfo]:
    have = set(indexed)
    out = []
    for entry in data if isinstance(data, list) else []:
        if not isinstance(entry, dict) or not entry.get("version"):
            continue
        version = str(entry["version"])
        out.append(VersionInfo(version, _status(entry), version in have))
    return out


def fetch_lifecycle(
    url_slugs: dict[str, str],
    previous: dict[str, list[VersionInfo]] | None = None,
) -> dict[str, list[VersionInfo]]:
    """Fetch versions.json per {key: docs url slug}. A failed fetch keeps the
    key's previous entry; a 404 means the product publishes no lifecycle."""
    out: dict[str, list[VersionInfo]] = {}
    cache: dict[str, list[VersionInfo] | None] = {}
    for key, slug in url_slugs.items():
        if slug not in cache:
            try:
                resp = requests.get(f"{BASE_URL}/{slug}/versions.json", timeout=FETCH_TIMEOUT)
                if resp.status_code == 404:
                    cache[slug] = []
                else:
                    resp.raise_for_status()
                    cache[slug] = parse_versions_json(resp.json())
            except Exception as e:
                log.warning("versions.json fetch failed for %s: %s", slug, e)
                cache[slug] = None
        got = cache[slug]
        if got is None:
            got = (previous or {}).get(key)
        if got is not None:  # [] = known, no list published
            out[key] = got
    return out


def save_lifecycle(path: Path, data: dict[str, list[VersionInfo]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {k: [{"version": v.version, "status": v.status} for v in vs]
               for k, vs in data.items()}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=1))
    tmp.replace(path)


def load_lifecycle(path: Path) -> dict[str, list[VersionInfo]]:
    try:
        raw = json.loads(path.read_text())
        return {k: [VersionInfo(e["version"], e["status"]) for e in vs]
                for k, vs in raw.items()}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def update_lifecycle(path: Path, repos: Iterable[str], url_map: dict) -> None:
    """Refresh lifecycle.json for `repos`. Never raises: it must not fail an ingest."""
    try:
        slugs = {r: url_map[r][0] for r in repos if r in url_map}
        previous = load_lifecycle(path)
        merged = {**previous, **fetch_lifecycle(slugs, previous)}
        save_lifecycle(path, merged)
    except Exception:
        log.exception("Lifecycle update failed (continuing)")


def repos_with_chunks(collection, batch: int = 5000) -> set[str]:
    """Repos that have any chunk in the collection, versioned or not."""
    out: set[str] = set()
    offset = 0
    while True:
        metas = collection.get(include=["metadatas"], limit=batch, offset=offset).get(
            "metadatas") or []
        if not metas:
            return out
        out.update(m["source_repo"] for m in metas if m.get("source_repo"))
        offset += batch


def _match_tier(name: str, repo: str, url_slug: str) -> int | None:
    """0: repo slug, short name or URL slug equals `name`; 1: short name
    without its -doc/-docs suffix does; None: no match."""
    short = repo.split("/")[-1].lower()
    if name in (repo.lower(), short, url_slug.lower()):
        return 0
    for suffix in ("-docs", "-doc"):
        if short.endswith(suffix) and name == short[: -len(suffix)]:
            return 1
    return None


def resolve_product(name: str, url_map: dict, present: Iterable[str] = ()) -> str | None:
    """Map a repo slug, short name or product name to a repo slug.

    Exact matches beat suffix-stripped ones. Ties (repos sharing a URL slug,
    e.g. pmm-doc and pmm) go to the repo with indexed content, then to the
    later map entry (newer repos are listed after the ones they replace)."""
    wanted = name.strip().lower()
    have = set(present)
    best: tuple | None = None
    for pos, (repo, (url_slug, _default)) in enumerate(url_map.items()):
        tier = _match_tier(wanted, repo, url_slug)
        if tier is None:
            continue
        key = (-tier, repo in have, pos)
        if best is None or key > best[0]:
            best = (key, repo)
    return best[1] if best else None


def _mark_current(rows: list[VersionInfo], default: str | None) -> list[VersionInfo]:
    """Chunks without a version tag are the current docs: mark the default
    version's row (else the latest, else the first)."""
    pick = next((i for i, r in enumerate(rows) if default and r.version == default), None)
    if pick is None:
        pick = next((i for i, r in enumerate(rows) if r.status == "latest"), 0)
    return [VersionInfo(r.version, r.status, True, "current docs, unversioned")
            if i == pick else r for i, r in enumerate(rows)]


def describe_versions(
    product: str,
    lifecycle: dict[str, list[VersionInfo]],
    indexed_by_repo: dict[str, list[str]],
    url_map: dict,
    present: Iterable[str] = (),
) -> dict:
    """Join stored lifecycle with what is indexed. `present` is the set of
    repos having any chunks; an empty index (both inputs empty) means the
    index status is unknown, not "not indexed"."""
    have = set(present)
    repo = resolve_product(product, url_map, have)
    if repo is None:
        return {"error": f"Unknown product {product!r}.", "known_products": sorted(url_map)}
    slug, default = url_map[repo]
    group = [r for r, (u, _d) in url_map.items() if u == slug]  # repos sharing the site
    unknown = not have and not any(indexed_by_repo.values())
    indexed = {v for r in group for v in indexed_by_repo.get(r, [])}
    in_index = any(r in have for r in group) or bool(indexed)
    listed = next((lifecycle[r] for r in [repo, *group] if r in lifecycle), None)
    rows = [VersionInfo(v.version, v.status, None if unknown else v.version in indexed)
            for v in listed or []]
    if rows and in_index and not indexed:
        rows = _mark_current(rows, default)
    return {
        "product": repo,
        "lifecycle_available": listed is not None,
        "index_status": "unknown" if unknown else ("indexed" if in_index else "not indexed"),
        "versions": [asdict(r) for r in rows],
        "indexed_versions": sorted(indexed),
    }


def _cell(row: dict) -> str:
    if row["indexed"] is None:
        return "unknown"
    if row["indexed"]:
        return f"yes ({row['note']})" if row.get("note") else "yes"
    return "no"


def _index_summary(result: dict) -> str:
    versions = ", ".join(result.get("indexed_versions", []))
    status = result.get("index_status")
    if status == "unknown":
        return "Index status unknown."
    if versions:
        return f"Versions indexed in DK: {versions}."
    if status == "indexed":
        return "Indexed in DK: current docs (unversioned)."
    return "Not indexed in DK."


def render_markdown(result: dict) -> str:
    if result.get("error"):
        known = ", ".join(result.get("known_products", []))
        return f"{result['error']} Known products: {known}"
    product = result["product"]
    rows = result.get("versions", [])
    if not rows:
        head = (f"No version list is published for {product}."
                if result.get("lifecycle_available", True)
                else f"Lifecycle data not available yet for {product} "
                     "(fetched at the next ingest).")
        return f"{head} {_index_summary(result)}"
    lines = [f"Versions of {product}", "",
             "| Version | Status | Indexed in DK |", "|---|---|---|"]
    lines += [f"| {r['version']} | {r['status']} | {_cell(r)} |" for r in rows]
    return "\n".join(lines)


def lookup(
    product: str,
    path: Path,
    indexed_by_repo: dict[str, list[str]],
    url_map: dict,
    present: Iterable[str] = (),
) -> dict:
    """Stored lifecycle only: never fetches, so it is safe on a request path."""
    return describe_versions(product, load_lifecycle(path), indexed_by_repo, url_map, present)
