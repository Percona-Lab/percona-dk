"""
Percona Developer Knowledge — Ingestion Pipeline

Clones Percona doc repos from GitHub, parses Markdown and reStructuredText
source files, chunks by h2/h3 headings, and loads into ChromaDB for
semantic search.  ChromaDB handles embedding locally via its default model
(all-MiniLM-L6-v2).

Supports incremental re-ingestion: on subsequent runs, only files whose
content changed since the last ingest are re-chunked and re-embedded.
"""

import json
import os
import re
import sys
import hashlib
import logging
from pathlib import Path

import chromadb
import git
from dotenv import load_dotenv

from percona_dk import models
from percona_dk.lexical import LexicalIndex, lexical_path
from percona_dk.retrieval import chunk_body

# Find .env relative to repo root so CLI commands work regardless of cwd.
_pkg_dir = Path(__file__).resolve().parent.parent.parent
_env_dir = Path.cwd()  # default; updated if we find an actual .env
for _candidate in [Path.cwd() / ".env", _pkg_dir / ".env"]:
    if _candidate.is_file():
        _env_dir = _candidate.parent
        load_dotenv(_candidate)
        break
else:
    load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
_raw_data = os.getenv("DATA_DIR", "data")
_data_path = Path(_raw_data)
DATA_DIR = (_env_dir / _data_path).resolve() if not _data_path.is_absolute() else _data_path.resolve()
REPOS_DIR = DATA_DIR / "repos"
CHROMA_DIR = DATA_DIR / "chroma"


def _files_marker() -> Path:
    """Change-detection state, one file per collection (the default
    collection keeps the historical name)."""
    name = models.collection_name()
    if name == models.BASE_COLLECTION:
        return DATA_DIR / ".last_ingest_files.json"
    return DATA_DIR / f".last_ingest_files-{name}.json"

# Version of the chunk text layout, stored in the files marker. When it
# differs from the stored one, every indexed file counts as changed so the
# next ingest re-chunks and re-embeds it (once). 2: context line (site >
# heading path) and canonical operator URLs. 3: the context line counts
# against the chunk size, ids hash the body only, `context` metadata.
# 4: ids also include the heading path.
CHUNK_FORMAT = 4
CHUNK_FORMAT_KEY = "__chunk_format__"


def _load_stored_hashes(marker: Path) -> dict:
    """File hashes of the last run; all marked stale when they were stored
    under another CHUNK_FORMAT (or none)."""
    if not marker.exists():
        return {}
    try:
        stored = json.loads(marker.read_text())
    except Exception:
        return {}
    if stored.pop(CHUNK_FORMAT_KEY, None) == CHUNK_FORMAT:
        return stored
    log.info("Chunk format changed; re-chunking every indexed file")
    return {key: {path: "" for path in files}
            for key, files in stored.items() if isinstance(files, dict)}


def _parse_repos(raw: str) -> list[tuple[str, str | None]]:
    """Parse a comma-separated REPOS string into (slug, branch) pairs.

    Each entry is either "owner/repo" (clone default branch) or
    "owner/repo:branch" (clone the named branch). Used to index multiple
    versions of a doc repo as separate corpora tagged with version metadata.
    """
    out: list[tuple[str, str | None]] = []
    for entry in (e.strip() for e in raw.split(",")):
        if not entry:
            continue
        if ":" in entry:
            slug, _, branch = entry.partition(":")
            out.append((slug.strip(), branch.strip() or None))
        else:
            out.append((entry, None))
    return out


DEFAULT_REPOS = _parse_repos(os.getenv("REPOS", "percona/psmysql-docs"))

MAX_CHUNK_CHARS = 4000  # rough limit to stay within token budget

_INTERACTIVE = sys.stdout.isatty()


def _bar(current: int, total: int, width: int = 35) -> str:
    filled = int(width * current / total) if total else width
    filled = min(filled, width)
    bar = "=" * filled + (">" if filled < width else "") + " " * (width - filled - (1 if filled < width else 0))
    pct = int(100 * current / total) if total else 100
    return f"[{bar}] {pct:3d}%  {current}/{total}"


# ---------------------------------------------------------------------------
# Repo cloning / pulling
# ---------------------------------------------------------------------------

def clone_or_pull(repo_slug: str, branch: str | None = None) -> Path | None:
    """Clone a GitHub repo (or pull if already cloned). Returns the local path, or None on failure.

    When `branch` is given, that branch is checked out and the local path is
    suffixed with `__<branch>` so multiple version-branches of the same repo
    can coexist on disk.
    """
    repo_url = f"https://github.com/{repo_slug}.git"
    base_name = repo_slug.replace("/", "_")
    local_name = f"{base_name}__{branch}" if branch else base_name
    local_path = REPOS_DIR / local_name

    try:
        if (local_path / ".git").exists():
            log.info("Pulling latest for %s%s", repo_slug, f"@{branch}" if branch else "")
            repo = git.Repo(local_path)
            repo.remotes.origin.pull()
        else:
            log.info("Cloning %s%s → %s", repo_url, f" (branch {branch})" if branch else "", local_path)
            local_path.mkdir(parents=True, exist_ok=True)
            kwargs = {"depth": 1}
            if branch:
                kwargs["branch"] = branch
            git.Repo.clone_from(repo_url, local_path, **kwargs)
    except git.GitCommandError as e:
        stderr = str(e).lower()
        if "repository not found" in stderr or "not found" in stderr:
            print(f"\n  ! Repo not found: {repo_slug}")
            print(f"    The repository https://github.com/{repo_slug} does not exist.")
            print("    Check the repo name in your .env file and remove or correct it.\n")
        elif "remote branch" in stderr and "not found" in stderr:
            print(f"\n  ! Branch '{branch}' not found in {repo_slug}\n")
        else:
            print(f"\n  ! Could not clone {repo_slug}: {e}\n")
        return None

    return local_path


# ---------------------------------------------------------------------------
# Markdown chunking
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$", re.MULTILINE)

# RST heading detection: a line of text followed by an underline of =, -, or ~.
# =  -> h1,  -  -> h2,  ~  -> h3  (common Sphinx convention)
_RST_HEADING_RE = re.compile(
    r"^(?P<title>.+)\n(?P<underline>[=\-~]{3,})\s*$", re.MULTILINE
)
_RST_LEVEL = {"=": 1, "-": 2, "~": 3}

DOC_EXTENSIONS = ("*.md", "*.rst")


# Map repo slug -> (docs.percona.com URL slug, default version segment).
# - URL slug is the path under docs.percona.com (may include sub-paths like
#   "percona-operator-for-mysql/ps").
# - Default version segment is what to put in the URL when no explicit branch
#   was indexed:
#     None -> use "latest"  (the docs site usually redirects to current LTS)
#     ""   -> omit the version segment entirely (e.g. /percona-toolkit/page/)
#     "3"  -> fixed (e.g. PMM, where docs are versioned by major)
# When an explicit branch IS indexed (multi-version repos), it always wins
# over the default and is inserted as the version segment.
_REPO_URL_MAP: dict[str, tuple[str, str | None]] = {
    "percona/psmysql-docs":         ("percona-server", None),
    "percona/pxc-docs":             ("percona-xtradb-cluster", None),
    "percona/pxb-docs":             ("percona-xtrabackup", None),
    "percona/pdmysql-docs":         ("percona-distribution-for-mysql", None),
    "percona/psmdb-docs":           ("percona-server-for-mongodb", None),
    "percona/postgresql-docs":      ("postgresql", None),
    "percona/pbm-docs":             ("percona-backup-mongodb", ""),
    "percona/pmm-doc":              ("percona-monitoring-and-management", "3"),
    # PMM 3 docs live in the product repo (pmm-doc is archived at PMM 2).
    "percona/pmm":                  ("percona-monitoring-and-management", "3"),
    # Operator sites are versioned; /latest/ is canonical (the older
    # /percona-operator-for-mysql/ps|pxc/ paths only redirect there).
    "percona/k8sps-docs":           ("percona-operator-for-mysql", None),
    "percona/k8spxc-docs":          ("percona-operator-for-xtradb-cluster", None),
    "percona/k8spsmdb-docs":        ("percona-operator-for-mongodb", None),
    "percona/k8spg-docs":           ("percona-operator-for-postgresql", None),
    "percona/percona-toolkit":      ("percona-toolkit", ""),
    "percona/pg_tde":               ("pg-tde", ""),
    "percona/pgsm-docs":            ("pg-stat-monitor", ""),
    "percona/percona-valkey-doc":   ("valkey", ""),
    "openeverest/everest-doc":      ("everest", ""),
    "percona/proxysql-admin-tool-doc": ("proxysql", ""),
    "percona/pcsm-docs":            ("percona-clustersync-for-mongodb", ""),
    "percona/pmm_dump_docs":        ("pmm-dump-documentation", ""),
    "percona/repo-config-docs":     ("percona-software-repositories", ""),
    # No public docs.percona.com pages — fall back to GitHub source URLs:
    # percona/ps-binlog-server-docs
}


def _build_page_url(repo_slug: str, file_path: str, version: str | None = None) -> str:
    """Construct a docs.percona.com URL from repo slug and file path.

    Uses _REPO_URL_MAP for the canonical product slug; falls back to a
    GitHub source URL for repos that aren't published on docs.percona.com.
    """
    rel = file_path
    # Strip the repo's doc-source folder prefix. Most repos keep docs under
    # docs/ (or source/ for older Sphinx layouts); pg_tde uses
    # documentation/docs/. Most-specific prefix first.
    for prefix in ("documentation/docs/", "docs/", "source/"):
        if rel.startswith(prefix):
            rel = rel[len(prefix):]
            break
    rel = re.sub(r"\.(md|rst)$", "", rel)
    rel = re.sub(r"/index$", "", rel)   # section index -> its directory
    if rel == "index":
        rel = ""                        # site root

    mapping = _REPO_URL_MAP.get(repo_slug)
    if mapping is None:
        # Unmapped repo: link to the GitHub source so users still get a
        # clickable target. Branch defaults to "main" if unknown.
        branch_seg = version or "main"
        return f"https://github.com/{repo_slug}/blob/{branch_seg}/{file_path}"

    url_slug, default_version = mapping
    if version:
        version_segment = version
    elif default_version is None:
        version_segment = "latest"
    else:
        version_segment = default_version  # "" allowed for unversioned URLs

    base = f"https://docs.percona.com/{url_slug}"
    if version_segment:
        base = f"{base}/{version_segment}"

    # docs.percona.com serves every product as static `.html`. The per-repo
    # mkdocs `use_directory_urls` setting only affects a local build, not the
    # published platform - a trailing-slash URL works solely because the site
    # redirects it to `.html`, so emit the canonical `.html` form directly.
    if rel == "":
        return f"{base}/"            # site / section root (serves index.html)
    return f"{base}/{rel}.html"


# ---------------------------------------------------------------------------
# Splitting long sections
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_RST_UNDERLINE_RE = re.compile(r"^([=\-~])\1{2,}\s*$")
_SPLIT_SLACK = 3  # room for the "\n" and "\n\n" joins added to a later part


def _section_heading(text: str) -> str:
    """Return the section's heading line(s) to repeat on later parts, or ''."""
    lines = text.split("\n", 2)
    if lines[0].startswith("#"):
        return lines[0].rstrip()
    if len(lines) > 1 and lines[0].strip() and _RST_UNDERLINE_RE.match(lines[1]):
        return f"{lines[0].rstrip()}\n{lines[1].rstrip()}"
    return ""


def _line_spans(text: str, start: int = 0, end: int | None = None) -> list[tuple[int, int]]:
    """(start, end) offsets of each line in text[start:end], newline excluded."""
    end = len(text) if end is None else end
    spans, pos = [], start
    while pos <= end:
        nl = text.find("\n", pos, end)
        stop = end if nl == -1 else nl
        spans.append((pos, stop))
        pos = stop + 1
    return spans


def _split_blocks(text: str) -> list[tuple[int, int]]:
    """Offsets of blocks: paragraphs, whole code fences, whole tables."""
    blocks: list[tuple[int, int]] = []
    cur: tuple[int, int] | None = None
    in_fence = False
    in_table = False

    def flush() -> None:
        nonlocal cur
        if cur:
            blocks.append(cur)
        cur = None

    def add(span: tuple[int, int]) -> None:
        nonlocal cur
        cur = (cur[0] if cur else span[0], span[1])

    for span in _line_spans(text):
        line = text[span[0]:span[1]]
        if in_fence:
            add(span)
            if _FENCE_RE.match(line):
                in_fence = False
                flush()
            continue
        if _FENCE_RE.match(line):
            flush()
            in_table = False
            add(span)
            in_fence = True
            continue
        if not line.strip():
            flush()
            in_table = False
            continue
        is_row = line.lstrip().startswith("|")
        if is_row != in_table:
            flush()
            in_table = is_row
        add(span)
    flush()
    return blocks


def _split_oversized(text: str, block: tuple[int, int], limit: int) -> list[tuple[int, int]]:
    """Split one block longer than `limit` at line boundaries (hard-slicing lines)."""
    pieces: list[tuple[int, int]] = []
    cur: tuple[int, int] | None = None
    for ls, le in _line_spans(text, *block):
        while le - ls > limit:
            if cur:
                pieces.append(cur)
                cur = None
            pieces.append((ls, ls + limit))
            ls += limit
        if cur and le - cur[0] > limit:
            pieces.append(cur)
            cur = (ls, le)
        else:
            cur = (cur[0] if cur else ls, le)
    if cur:
        pieces.append(cur)
    return pieces


def split_text(text: str, max_chars: int = MAX_CHUNK_CHARS, overlap: int = 200) -> list[str]:
    """Split a section into parts of at most ~max_chars instead of truncating it.

    Splits at blank lines and never inside a fenced code block or a Markdown
    table unless that block alone exceeds the limit (then at line boundaries).
    Every part body is a verbatim slice of `text`, so part 0 is a prefix of it.
    Each part after the first starts with the section's heading line followed
    by the last `overlap` characters of the previous part, so parts stay
    self-describing. A part is at most max_chars + overlap + len(heading).
    """
    if len(text) <= max_chars:
        return [text]

    heading = _section_heading(text)
    budget = max(max_chars - _SPLIT_SLACK, 1)
    units: list[tuple[int, int]] = []
    for block in _split_blocks(text):
        if block[1] - block[0] > budget:
            units.extend(_split_oversized(text, block, budget))
        else:
            units.append(block)

    bodies: list[str] = []
    cur_s = cur_e = None
    for us, ue in units:
        if cur_s is not None and ue - cur_s > budget:
            bodies.append(text[0 if not bodies else cur_s:cur_e])
            cur_s = us
        elif cur_s is None:
            cur_s = us
        cur_e = ue
    if cur_s is not None:
        bodies.append(text[0 if not bodies else cur_s:cur_e])

    parts = [bodies[0]]
    for prev, body in zip(bodies, bodies[1:]):
        tail = prev[-overlap:] if overlap > 0 else ""
        prefix = f"{heading}\n" if heading else ""
        parts.append(f"{prefix}{tail}\n\n{body}" if tail else f"{prefix}{body}")
    return parts


def context_line(site: str, hierarchy: list[str]) -> str:
    """ "site > h1 > h2": the page title and product a section belongs to,
    so that a section such as "Before you begin" says what it is about in
    the embedding and the keyword index. "" when there is nothing to add."""
    return " > ".join(p for p in [site, *hierarchy] if p)


def _make_chunks(
    text: str, repo_slug: str, file_path: str, version_tag: str,
    hierarchy: list[str], page_url: str, site: str | None = None,
) -> list[dict]:
    """Chunks of one section. With `site` (not None) every chunk's text
    starts with its context line and a blank line; the section body is
    split with that much less room, so chunks stay within the usual size
    and part 0's body is still a verbatim prefix of the section."""
    context = context_line(site, hierarchy) if site is not None else ""
    room = MAX_CHUNK_CHARS - (len(context) + 2 if context else 0)
    lead = f"{context}\n\n" if context else ""
    return [
        {
            "text": f"{lead}{part}",
            "context": context,
            "source_repo": repo_slug,
            "version": version_tag,
            "file_path": file_path,
            "heading_hierarchy": list(hierarchy),
            "page_url": page_url,
            "part": n,
        }
        for n, part in enumerate(split_text(text, max(room, MAX_CHUNK_CHARS // 2)))
    ]


def chunk_markdown(text: str, repo_slug: str, file_path: str, version: str | None = None,
                   site: str | None = None) -> list[dict]:
    """Split a Markdown file into chunks at h2/h3 boundaries."""
    headings: list[tuple[int, int, str]] = []
    for m in _HEADING_RE.finditer(text):
        headings.append((m.start(), len(m.group(1)), m.group(2).strip()))

    page_url = _build_page_url(repo_slug, file_path, version)
    version_tag = version or ""

    if not headings:
        stripped = text.strip()
        if not stripped:
            return []
        return _make_chunks(stripped, repo_slug, file_path, version_tag, [], page_url, site)

    chunks: list[dict] = []
    hierarchy: list[str] = []

    for i, (pos, level, title) in enumerate(headings):
        start = pos
        end = headings[i + 1][0] if i + 1 < len(headings) else len(text)
        section_text = text[start:end].strip()
        if not section_text:
            continue
        hierarchy = [h for j, h in enumerate(hierarchy) if j < level - 1]
        while len(hierarchy) < level - 1:
            hierarchy.append("")
        hierarchy = hierarchy[: level - 1] + [title]
        chunks.extend(_make_chunks(
            section_text, repo_slug, file_path, version_tag, hierarchy, page_url, site))

    pre_heading_text = text[: headings[0][0]].strip()
    if pre_heading_text:
        chunks[0:0] = _make_chunks(
            pre_heading_text, repo_slug, file_path, version_tag, [], page_url, site)

    return chunks


def chunk_rst(text: str, repo_slug: str, file_path: str, version: str | None = None,
              site: str | None = None) -> list[dict]:
    """Split a reStructuredText file into chunks at heading boundaries."""
    headings: list[tuple[int, int, str]] = []
    for m in _RST_HEADING_RE.finditer(text):
        char = m.group("underline")[0]
        level = _RST_LEVEL.get(char, 2)
        title = m.group("title").strip().strip(":").strip("`").strip()
        if title:
            headings.append((m.start(), level, title))

    page_url = _build_page_url(repo_slug, file_path, version)
    version_tag = version or ""

    if not headings:
        stripped = text.strip()
        if not stripped:
            return []
        return _make_chunks(stripped, repo_slug, file_path, version_tag, [], page_url, site)

    chunks: list[dict] = []
    hierarchy: list[str] = []

    for i, (pos, level, title) in enumerate(headings):
        start = pos
        end = headings[i + 1][0] if i + 1 < len(headings) else len(text)
        section_text = text[start:end].strip()
        if not section_text:
            continue
        hierarchy = [h for j, h in enumerate(hierarchy) if j < level - 1]
        while len(hierarchy) < level - 1:
            hierarchy.append("")
        hierarchy = hierarchy[: level - 1] + [title]
        chunks.extend(_make_chunks(
            section_text, repo_slug, file_path, version_tag, hierarchy, page_url, site))

    pre_heading_text = text[: headings[0][0]].strip()
    if pre_heading_text:
        chunks[0:0] = _make_chunks(
            pre_heading_text, repo_slug, file_path, version_tag, [], page_url, site)

    return chunks


# ---------------------------------------------------------------------------
# Walk repo and collect chunks
# ---------------------------------------------------------------------------

# Product repos that hold their docs in a subfolder: only that folder is
# indexed, not the code repo's READMEs and changelogs.
_DOC_ROOTS: dict[str, str] = {
    "percona/pmm": "documentation/docs",
}


def _find_doc_files(repo_path: Path, doc_root: str = "") -> list[Path]:
    """Return all .md and .rst files under doc_root in a repo, sorted."""
    base = repo_path / doc_root if doc_root else repo_path
    files = []
    for ext in DOC_EXTENSIONS:
        files.extend(base.rglob(ext))
    return sorted(set(files))


# mkdocs configs that may hold the site name. mkdocs.yml first: when it
# INHERITs mkdocs-base.yml and sets site_name, its value wins.
_MKDOCS_CONFIGS = ("mkdocs.yml", "mkdocs-base.yml",
                   "documentation/mkdocs.yml", "documentation/mkdocs-base.yml")
_SITE_NAME_RE = re.compile(r"^site_name:[ \t]*(.*?)[ \t]*$", re.M)


def _site_name(repo_path: Path) -> str:
    """The docs site's name from its mkdocs config ("" if none)."""
    for rel in _MKDOCS_CONFIGS:
        cfg = repo_path / rel
        if not cfg.is_file():
            continue
        m = _SITE_NAME_RE.search(cfg.read_text(encoding="utf-8", errors="replace"))
        if m:
            name = m.group(1).strip().strip("'\"").strip()
            if name:
                return name
    return ""


def _chunk_file(repo_slug: str, repo_path: Path, rel_path: str,
                version: str | None, site: str) -> list[dict]:
    path = repo_path / rel_path
    text = path.read_text(encoding="utf-8", errors="replace")
    chunker = chunk_rst if path.suffix == ".rst" else chunk_markdown
    return chunker(text, repo_slug, rel_path, version, site=site)


def collect_chunks(repo_slug: str, repo_path: Path, version: str | None = None) -> list[dict]:
    """Walk all doc files (.md, .rst) in a repo and return chunks."""
    all_chunks: list[dict] = []
    doc_files = _find_doc_files(repo_path, _DOC_ROOTS.get(repo_slug, ""))
    site = _site_name(repo_path)
    log.info("Found %d doc files in %s%s", len(doc_files), repo_slug, f"@{version}" if version else "")
    for doc_file in doc_files:
        rel_path = str(doc_file.relative_to(repo_path))
        if any(part.startswith(".") for part in Path(rel_path).parts):
            continue
        all_chunks.extend(_chunk_file(repo_slug, repo_path, rel_path, version, site))
    log.info("Collected %d chunks from %s%s", len(all_chunks), repo_slug, f"@{version}" if version else "")
    return all_chunks


def _scan_file_hashes(repo_slug: str, repo_path: Path) -> dict[str, str]:
    """Return {rel_path: sha256} for all tracked doc files in the repo."""
    hashes = {}
    for doc_file in _find_doc_files(repo_path, _DOC_ROOTS.get(repo_slug, "")):
        rel_path = str(doc_file.relative_to(repo_path))
        if any(part.startswith(".") for part in Path(rel_path).parts):
            continue
        hashes[rel_path] = hashlib.sha256(doc_file.read_bytes()).hexdigest()
    return hashes


# ---------------------------------------------------------------------------
# ChromaDB helpers
# ---------------------------------------------------------------------------

def _get_collection(create: bool = False) -> chromadb.Collection:
    client = chromadb.PersistentClient(path=str(CHROMA_DIR))
    if create:
        return client.get_or_create_collection(
            name=models.collection_name(),
            metadata={"hnsw:space": "cosine"},
            embedding_function=models.embedding_function(),
        )
    return client.get_collection(
        name=models.collection_name(),
        embedding_function=models.embedding_function(),
    )


# Page size for --rebuild-lexical reads from the collection.
LEXICAL_PAGE_SIZE = 5000


def _lexical_index() -> LexicalIndex:
    """Keyword index next to the collection (same ids as Chroma)."""
    return LexicalIndex(lexical_path(CHROMA_DIR, models.collection_name()))


# Set when the keyword index could not be built at the start of an ingest:
# mirror writes are skipped for the rest of that run, so they cannot create
# a partial lexical.db that servers would trust.
_lexical_suspended = False


def _lexical_write(op: str, fn, *args) -> None:
    """Mirror a Chroma write into the keyword index. A failure is logged,
    not raised: vector search keeps working and --rebuild-lexical repairs
    the index."""
    if _lexical_suspended:
        return
    try:
        fn(*args)
    except Exception as e:
        log.error("Keyword index %s failed (%s); run "
                  "`python -m percona_dk.ingest --rebuild-lexical`", op, e)


def rebuild_lexical(collection: chromadb.Collection) -> int:
    """Rebuild lexical.db from the collection without re-embedding.

    Builds into a temp file next to the target and swaps it in with
    os.replace, so servers never read a half-built index. Returns the
    number of chunks indexed.
    """
    target = lexical_path(CHROMA_DIR, models.collection_name())
    tmp = target.with_name(target.name + ".tmp")
    tmp.unlink(missing_ok=True)
    index = LexicalIndex(tmp)
    total = 0
    try:
        while True:
            page = collection.get(include=["documents", "metadatas"],
                                  limit=LEXICAL_PAGE_SIZE, offset=total)
            if not page["ids"]:
                break
            index.upsert(page["ids"], page["documents"], page["metadatas"])
            total += len(page["ids"])
            log.info("Keyword index: %d chunks", total)
        if total == 0:
            index.upsert([], [], [])  # still create an empty table
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return total


def _prepare_lexical(collection: chromadb.Collection,
                     collection_exists: bool) -> None:
    """Make lexical.db match the collection before this ingest's writes.

    New collection: drop any old lexical.db (its ids are gone) and start an
    empty one. Existing collection without lexical.db (indexed before the
    keyword index existed), or whose lexical.db row count differs from the
    collection's (a failed mirror write, or a stray file such as one a
    test run left): rebuild it from the collection. If that build
    fails, no lexical.db is left behind and mirror writes are skipped for
    this run, so servers stay on vector search instead of a partial index.
    """
    global _lexical_suspended
    _lexical_suspended = False
    index = _lexical_index()
    if not collection_exists:
        index.path.unlink(missing_ok=True)
        _lexical_write("create", index.upsert, [], [], [])
        return
    if index.exists:
        try:
            have = index.count()
        except Exception:  # unreadable file: rebuild it
            have = -1
        want = collection.count()
        if have == want:
            return
        log.info("Keyword index has %d rows, collection %d chunks; "
                 "rebuilding it", have, want)
    else:
        log.info("Keyword index missing; building it from the collection")
    try:
        rebuild_lexical(collection)
    except Exception as e:
        index.path.unlink(missing_ok=True)
        _lexical_suspended = True
        log.error("Keyword index build failed (%s); skipping keyword index "
                  "writes for this ingest. Servers use vector search only "
                  "until `python -m percona_dk.ingest --rebuild-lexical` "
                  "succeeds", e)


def _delete_chunks_for_files(
    collection: chromadb.Collection,
    repo_slug: str,
    file_paths: list[str],
    version: str | None = None,
) -> int:
    """Delete all chunks belonging to specific files (optionally scoped to a version).

    Returns count deleted.
    """
    total_deleted = 0
    version_tag = version or ""
    for file_path in file_paths:
        try:
            results = collection.get(
                where={"$and": [
                    {"source_repo": {"$eq": repo_slug}},
                    {"version": {"$eq": version_tag}},
                    {"file_path": {"$eq": file_path}},
                ]}
            )
            if results["ids"]:
                collection.delete(ids=results["ids"])
                _lexical_write("delete", _lexical_index().delete, results["ids"])
                total_deleted += len(results["ids"])
        except Exception as e:
            log.warning("Could not delete chunks for %s@%s:%s: %s", repo_slug, version_tag, file_path, e)
    return total_deleted


def _delete_all_repo_chunks(
    collection: chromadb.Collection,
    repo_slug: str,
    version: str | None = None,
) -> int:
    """Delete all chunks for a repo (optionally scoped to a version). Returns count deleted."""
    version_tag = version or ""
    try:
        results = collection.get(
            where={"$and": [
                {"source_repo": {"$eq": repo_slug}},
                {"version": {"$eq": version_tag}},
            ]}
        )
        if results["ids"]:
            collection.delete(ids=results["ids"])
            _lexical_write("delete", _lexical_index().delete, results["ids"])
            return len(results["ids"])
    except Exception as e:
        log.warning("Could not delete chunks for %s@%s: %s", repo_slug, version_tag, e)
    return 0


def _upsert_chunks(collection: chromadb.Collection, chunks: list[dict], label: str = "") -> int:
    """Upsert chunks into ChromaDB with dedup. Returns count upserted."""
    seen_ids: set[str] = set()
    ids, documents, metadatas = [], [], []

    for chunk in chunks:
        version_tag = chunk.get("version", "") or ""
        # Only mix the version into the id when it is non-empty, so unversioned
        # content (community blog/forum, single-branch repos) keeps stable ids
        # across the multi-version migration. Multi-version repos still get
        # disambiguated because their chunks always carry a version_tag.
        # Ids hash the section body, not the context line, so the line does
        # not eat into the 500 characters that tell sections apart.
        body = chunk_body(chunk["text"], chunk.get("context", ""))
        if version_tag:
            id_key = f"{chunk['source_repo']}:{version_tag}:{chunk['file_path']}:{body[:500]}"
        else:
            id_key = f"{chunk['source_repo']}:{chunk['file_path']}:{body[:500]}"
        # The heading path keeps identical sections under different parents
        # in one file (e.g. two "Before you begin") apart. Chunks without a
        # context line (community content) keep their existing ids.
        context = chunk.get("context", "") or ""
        if context:
            id_key = f"{id_key}#c{context}"
        part = int(chunk.get("part", 0) or 0)
        if part:
            id_key = f"{id_key}#p{part}"
        chunk_id = hashlib.sha256(id_key.encode()).hexdigest()
        if chunk_id in seen_ids:
            continue
        seen_ids.add(chunk_id)
        ids.append(chunk_id)
        documents.append(chunk["text"])
        metadatas.append(
            {
                "source_repo": chunk["source_repo"],
                "version": version_tag,
                "file_path": chunk["file_path"],
                "heading_hierarchy": " > ".join(chunk["heading_hierarchy"]),
                "page_url": chunk["page_url"],
                "part": part,
                "context": chunk.get("context", "") or "",
            }
        )

    batch_size = 500
    total = len(ids)
    first = True
    for i in range(0, total, batch_size):
        end = min(i + batch_size, total)
        if _INTERACTIVE:
            step = label or metadatas[i].get("source_repo", "")
            if not first:
                print("\033[2A\033[2K", end="", flush=True)
            print(f"  {_bar(end, total)}", flush=True)
            print(f"  \033[2m{step}\033[0m", flush=True)
            first = False
        else:
            log.info("Embedding + upserting batch %d-%d of %d", i, end, total)
        collection.upsert(
            ids=ids[i:end],
            documents=documents[i:end],
            metadatas=metadatas[i:end],
        )
        _lexical_write("upsert", _lexical_index().upsert, ids[i:end],
                       documents[i:end], metadatas[i:end])

    if _INTERACTIVE and total > 0:
        print("\033[2A\033[2K", end="", flush=True)
        print(f"  {_bar(total, total)}  done", flush=True)
        print(f"  \033[2m{total} chunks embedded\033[0m", flush=True)

    return total


# ---------------------------------------------------------------------------
# Main ingestion
# ---------------------------------------------------------------------------

def ingest(repos: list[tuple[str, str | None]] | list[str] | None = None) -> dict:
    """Run the ingestion pipeline. Uses incremental updates when possible.

    `repos` may be a list of (slug, branch) tuples, or legacy list of plain
    slug strings (treated as default branch). When omitted, DEFAULT_REPOS is
    used. Each (slug, branch) is treated as a distinct corpus, with chunks
    tagged with the branch as a `version` metadata field.
    """
    if repos is None:
        repo_specs: list[tuple[str, str | None]] = DEFAULT_REPOS
    else:
        repo_specs = [r if isinstance(r, tuple) else (r, None) for r in repos]
    total_repos = len(repo_specs)

    # Load stored file hashes from last run. Keys are "slug" (single-branch)
    # or "slug@branch" (multi-version) so different branches have isolated
    # change-detection state.
    files_marker = _files_marker()
    stored_hashes = _load_stored_hashes(files_marker)

    # Get or create ChromaDB collection
    try:
        collection = _get_collection(create=False)
        collection_exists = True
    except Exception:
        collection = _get_collection(create=True)
        collection_exists = False

    _prepare_lexical(collection, collection_exists)

    new_hashes: dict[str, dict[str, str]] = {}
    total_added = 0
    total_deleted = 0

    for idx, (repo_slug, branch) in enumerate(repo_specs, 1):
        label = f"{repo_slug}@{branch}" if branch else repo_slug
        hash_key = f"{repo_slug}@{branch}" if branch else repo_slug
        if _INTERACTIVE:
            print(f"  [{idx}/{total_repos}] {label} ...", flush=True)
        else:
            log.info("[%d/%d] Processing %s", idx, total_repos, label)

        repo_path = clone_or_pull(repo_slug, branch)
        if repo_path is None:
            if _INTERACTIVE:
                print(f"\033[A\033[2K  [{idx}/{total_repos}] {label}  (skipped - not found)", flush=True)
            continue

        current_hashes = _scan_file_hashes(repo_slug, repo_path)
        new_hashes[hash_key] = current_hashes
        repo_stored = stored_hashes.get(hash_key, {})

        # Determine what changed
        changed = [p for p, h in current_hashes.items() if repo_stored.get(p) != h]
        deleted = [p for p in repo_stored if p not in current_hashes]

        if collection_exists and repo_stored:
            if not changed and not deleted:
                if _INTERACTIVE:
                    print(f"\033[A\033[2K  [{idx}/{total_repos}] {label}  (no changes)", flush=True)
                else:
                    log.info("No changes in %s", label)
                continue

            # Incremental: delete stale chunks, re-embed changed files
            if _INTERACTIVE:
                print(f"\033[A\033[2K  [{idx}/{total_repos}] {label}  ({len(changed)} changed, {len(deleted)} deleted)", flush=True)
            else:
                log.info("%s: %d changed, %d deleted files", label, len(changed), len(deleted))

            if deleted or changed:
                n_del = _delete_chunks_for_files(collection, repo_slug, deleted + changed, branch)
                total_deleted += n_del

            # Re-chunk and upsert changed files
            chunks: list[dict] = []
            site = _site_name(repo_path)
            for file_path in changed:
                if (repo_path / file_path).exists():
                    chunks.extend(_chunk_file(repo_slug, repo_path, file_path,
                                              branch, site))

            if chunks:
                if _INTERACTIVE:
                    print(f"\n  Embedding {len(chunks)} updated chunks ({label})...", flush=True)
                n_added = _upsert_chunks(collection, chunks, label=label)
                total_added += n_added

        else:
            # First time seeing this repo+branch - full chunk and embed
            if _INTERACTIVE:
                print(f"\033[A\033[2K  [{idx}/{total_repos}] {label}  (new - full ingest)...", flush=True)
            chunks = collect_chunks(repo_slug, repo_path, branch)
            if _INTERACTIVE:
                print(f"\n  Embedding {len(chunks)} chunks ({label})...", flush=True)
            if chunks:
                n_added = _upsert_chunks(collection, chunks, label=label)
                total_added += n_added
                if _INTERACTIVE:
                    print(f"\033[A\033[2K  [{idx}/{total_repos}] {label}  ({len(chunks)} chunks)", flush=True)

    # Persist updated file hashes (merge: keep repos not in this run unchanged)
    merged_hashes = {**stored_hashes, **new_hashes,
                     CHUNK_FORMAT_KEY: CHUNK_FORMAT}
    files_marker.parent.mkdir(parents=True, exist_ok=True)
    files_marker.write_text(json.dumps(merged_hashes))

    # Community content (blog + forum) — shares the same collection.
    community_stats = {}
    try:
        from percona_dk.community import ingest_community
        if _INTERACTIVE:
            print("  [community] blog + forum ...", flush=True)
        community_stats = ingest_community(collection)
        total_added += community_stats.get("blog_added", 0) + community_stats.get("forum_added", 0)
        total_deleted += community_stats.get("blog_deleted", 0) + community_stats.get("forum_deleted", 0)
    except Exception:
        log.exception("Community ingestion failed (continuing)")

    # Version lifecycle (latest/supported/EOL); never fails the ingest.
    from percona_dk import lifecycle
    lifecycle.update_lifecycle(
        lifecycle.lifecycle_path(CHROMA_DIR), [slug for slug, _ in repo_specs], _REPO_URL_MAP)

    # Write timestamp marker for auto-refresh checks
    marker = DATA_DIR / ".last_ingest"
    marker.write_text(str(__import__("time").time()))

    stats = {
        "repos": repos,
        "chunks_added": total_added,
        "chunks_deleted": total_deleted,
        "collection_count": collection.count(),
        "community": community_stats,
    }
    if not _INTERACTIVE:
        log.info("Ingestion complete: %s", stats)
    return stats


def main():
    """CLI entrypoint for percona-dk-ingest."""
    import argparse
    import time

    parser = argparse.ArgumentParser(prog="percona-dk-ingest")
    parser.add_argument(
        "--rebuild-lexical", action="store_true",
        help="Rebuild the keyword index (lexical.db) from the existing "
             "collection without re-embedding, then exit.")
    args, _unknown = parser.parse_known_args()
    if args.rebuild_lexical:
        start = time.monotonic()
        try:
            collection = _get_collection(create=False)
        except Exception as e:
            print(f"error: no collection {models.collection_name()!r} in {CHROMA_DIR} "
                  f"({e}); run `python -m percona_dk.ingest` first",
                  file=sys.stderr)
            sys.exit(1)
        n = rebuild_lexical(collection)
        size = lexical_path(CHROMA_DIR, models.collection_name()).stat().st_size
        print(f"Keyword index rebuilt: {n} chunks, {size / 1e6:.1f} MB, "
              f"{time.monotonic() - start:.1f}s")
        return

    from percona_dk.version_check import print_version_notice
    print_version_notice()
    result = ingest()
    added = result["chunks_added"]
    deleted = result["chunks_deleted"]
    total = result["collection_count"]
    print(f"\n✓ Ingestion complete: {added} added, {deleted} removed — {total} chunks total")


if __name__ == "__main__":
    main()
