"""Turn mkdocs source Markdown into text close to what the built site shows.

The docs repos are written for mkdocs with pymdownx.snippets (``--8<--``
includes), mkdocs-macros (``{{ var }}`` from ``extra:`` and ``variables.yml``)
and admonition / content-tab syntax. Indexing the raw git text would put that
build syntax into the embeddings and leave out included content, so ingest
runs ``render_text`` on each Markdown file before chunking.

Everything here is best effort and never raises on bad input: a snippet that
cannot be found is dropped, an expression that cannot be resolved is removed.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

MAX_INCLUDE_DEPTH = 6

# Hashes of ingested files include the rendered text, so bump this when the
# rendering rules change in a way that should re-embed files.
RENDER_VERSION = 1


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

class _ConfigLoader(yaml.SafeLoader):
    """SafeLoader that tolerates mkdocs-only tags and keeps ``2_2_0`` a string."""


def _ignore_tag(loader, tag_suffix, node):  # noqa: ARG001
    """Constructor for mkdocs-only tags such as ``!!python/name:...``.

    Returning None means the tagged value is never evaluated or imported, so
    loading a repo's config cannot execute anything.
    """
    return None


_ConfigLoader.add_multi_constructor("tag:yaml.org,2002:python/", _ignore_tag)
_ConfigLoader.add_multi_constructor("!", _ignore_tag)
_INT_TAG = "tag:yaml.org,2002:int"
_ConfigLoader.yaml_implicit_resolvers = {
    ch: [(tag, rx) for tag, rx in resolvers if tag != _INT_TAG]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_ConfigLoader.add_implicit_resolver(_INT_TAG, re.compile(r"^[-+]?(?:0|[1-9][0-9]*)$"),
                                    list("-+0123456789"))


def _load_yaml(path: Path) -> dict:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_ConfigLoader)  # noqa: S506
    except (OSError, yaml.YAMLError) as exc:
        log.warning("Cannot read %s, rendering without it: %s", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _merge(parent: Any, child: Any) -> Any:
    """Merge two config values the way mkdocs INHERIT does (dicts deep, lists joined)."""
    if isinstance(parent, dict) and isinstance(child, dict):
        out = dict(parent)
        for key, value in child.items():
            out[key] = _merge(parent[key], value) if key in parent else value
        return out
    if isinstance(parent, list) and isinstance(child, list):
        return [*parent, *child]
    return child


def _load_config(path: Path, _seen: frozenset[Path] = frozenset()) -> dict:
    """Load an mkdocs config, following ``INHERIT:`` chains."""
    path = path.resolve()
    if path in _seen:
        log.debug("INHERIT cycle at %s", path)
        return {}
    cfg = _load_yaml(path)
    parent_ref = cfg.pop("INHERIT", None)
    if isinstance(parent_ref, str):
        parent = _load_config(path.parent / parent_ref, _seen | {path})
        return _merge(parent, cfg)
    return cfg


def _snippet_options(cfg: dict) -> dict:
    exts = cfg.get("markdown_extensions") or []
    opts: dict = {}
    entries = exts.items() if isinstance(exts, dict) else (
        (k, v) for e in exts if isinstance(e, dict) for k, v in e.items()
    )
    for name, value in entries:
        if name == "pymdownx.snippets" and isinstance(value, dict):
            opts.update(value)
    return opts


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _macros_options(cfg: dict) -> dict:
    plugins = cfg.get("plugins") or []
    entries = plugins.items() if isinstance(plugins, dict) else (
        (k, v) for p in plugins if isinstance(p, dict) for k, v in p.items()
    )
    opts: dict = {}
    for name, value in entries:
        if name == "macros" and isinstance(value, dict):
            opts.update(value)
    return opts


@dataclass
class MkdocsContext:
    """What is needed to render the pages of one docs repo."""

    root: Path
    config_dir: Path
    docs_dir: Path
    snippet_bases: list[Path]
    variables: dict = field(default_factory=dict)
    config: dict = field(default_factory=dict)
    warned: set = field(default_factory=set)
    current_source: str = ""


_CONFIG_CANDIDATES = ("mkdocs.yml", "documentation/mkdocs.yml", "mkdocs.yaml")


def load_context(repo_path: Path) -> MkdocsContext | None:
    """Build the render context for a repo, or None if it has no mkdocs config."""
    for rel in _CONFIG_CANDIDATES:
        cfg_path = repo_path / rel
        if cfg_path.is_file():
            break
    else:
        return None
    cfg = _load_config(cfg_path)
    config_dir = cfg_path.resolve().parent
    root = repo_path.resolve()

    bases = [str(b) for b in _as_list(_snippet_options(cfg).get("base_path", ["."]))]
    snippet_bases = [(config_dir / b).resolve() for b in bases]

    variables: dict = {}
    extra = cfg.get("extra")
    if isinstance(extra, dict):
        variables.update(extra)
    for ref in _as_list(_macros_options(cfg).get("include_yaml")):
        refs = ref.values() if isinstance(ref, dict) else [ref]
        for item in refs:
            if isinstance(item, str):
                variables.update(_load_yaml(config_dir / item))

    docs_dir = config_dir / str(cfg.get("docs_dir") or "docs")
    return MkdocsContext(root=root, config_dir=config_dir, docs_dir=docs_dir.resolve(),
                         snippet_bases=snippet_bases, variables=variables, config=cfg)


# ---------------------------------------------------------------------------
# Snippets (pymdownx.snippets)
# ---------------------------------------------------------------------------

_SNIP_MARK = r";?-+8<-+"
_SECTION_MARK_RE = re.compile(rf"^\s*{_SNIP_MARK}\s*\[(start|end):([^\]\s]+)\]\s*$")
_SNIP_LINE_RE = re.compile(r"^(?P<indent>\s*)(?P<semi>;?)-+8<-+\s*(?:(?P<q>[\"'])(?P<path>.+?)(?P=q))?\s*$")
_SNIP_BLOCK_RE = re.compile(r"^(?P<indent>\s*)-+8<-+\s*$")
_RANGE_RE = re.compile(r"^(?P<path>.+?):(?P<start>\d*)(?::(?P<end>\d*))?$")
_SECTION_REF_RE = re.compile(r"^(?P<path>.+?):(?P<section>[A-Za-z_][\w.-]*)$")


def _read_snippet(spec: str, ctx: MkdocsContext) -> list[str] | None:
    """Return the lines a snippet reference resolves to, or None if unavailable."""
    start = end = None
    section = None
    path_part = spec
    sec = _SECTION_REF_RE.match(spec)
    rng = _RANGE_RE.match(spec)
    if sec:
        path_part, section = sec.group("path"), sec.group("section")
    elif rng and (rng.group("start") or rng.group("end")):
        path_part = rng.group("path")
        start = int(rng.group("start")) if rng.group("start") else None
        end = int(rng.group("end")) if rng.group("end") else None
        if start is not None and rng.group("end") is None:
            end = start

    for base in ctx.snippet_bases:
        candidate = (base / path_part).resolve()
        # like pymdownx restrict_base_path: stay inside the base dir (and the repo)
        if (candidate.is_file() and candidate.is_relative_to(base)
                and candidate.is_relative_to(ctx.root)):
            break
    else:
        return None
    try:
        lines = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    if section is not None:
        lines = _extract_section(lines, section)
    elif start is not None or end is not None:
        lines = lines[(start - 1 if start else 0):end]
    return [ln for ln in lines if not _SECTION_MARK_RE.match(ln)]


def _extract_section(lines: list[str], name: str) -> list[str]:
    out: list[str] = []
    inside = False
    for ln in lines:
        m = _SECTION_MARK_RE.match(ln)
        if m and m.group(2) == name:
            if m.group(1) == "start":
                inside = True
            elif inside:
                break
            continue
        if inside:
            out.append(ln)
    return out


def _indent_lines(lines: list[str], indent: str) -> list[str]:
    return [indent + ln if ln.strip() else ln for ln in lines]


def resolve_snippets(text: str, ctx: MkdocsContext, _depth: int = 0,
                     _stack: tuple[str, ...] = ()) -> str:
    """Expand ``--8<--`` includes (inline and block form), recursively."""
    out: list[str] = []
    in_block = False
    block_indent = ""
    for line in text.split("\n"):
        if in_block:
            if _SNIP_BLOCK_RE.match(line):
                in_block = False
                continue
            spec = line.strip()
            if spec:
                out.extend(_include(spec, block_indent, ctx, _depth, _stack))
            continue
        if _SECTION_MARK_RE.match(line):
            continue
        m = _SNIP_LINE_RE.match(line)
        if m and m.group("path"):
            if m.group("semi"):
                continue  # commented-out include
            out.extend(_include(m.group("path"), m.group("indent"), ctx, _depth, _stack))
            continue
        b = _SNIP_BLOCK_RE.match(line)
        if b and not b.group(0).startswith(";"):
            in_block = True
            block_indent = b.group("indent")
            continue
        out.append(line)
    return "\n".join(out)


def _include(spec: str, indent: str, ctx: MkdocsContext, depth: int,
             stack: tuple[str, ...]) -> list[str]:
    # mkdocs-macros runs before snippets, so file names may hold {{ vars }}
    spec = _subst_line(spec, [ctx.variables], keep_unresolved=True)
    if depth >= MAX_INCLUDE_DEPTH or spec in stack:
        log.debug("Snippet recursion stopped at %s", spec)
        return []
    lines = _read_snippet(spec, ctx)
    if lines is None:
        key = (ctx.current_source, spec)
        if key not in ctx.warned:
            ctx.warned.add(key)
            log.warning("Snippet not found, dropped: %s (in %s)", spec, ctx.current_source or "?")
        return []
    nested = resolve_snippets("\n".join(lines), ctx, depth + 1, (*stack, spec))
    return _indent_lines(nested.split("\n"), indent) if nested else []


# ---------------------------------------------------------------------------
# Macros (mkdocs-macros)
# ---------------------------------------------------------------------------

_RAW_RE = re.compile(r"\{%-?\s*raw\s*-?%\}(.*?)\{%-?\s*endraw\s*-?%\}", re.S)
_SET_RE = re.compile(r"\{%-?\s*set\s+(\w+)\s*=\s*(['\"])(.*?)\2\s*-?%\}")
_INCLUDE_RE = re.compile(r"\{%-?\s*include\s+(['\"])(.+?)\1\s*-?%\}")
_BLOCK_TAG_RE = re.compile(r"\{%.*?%\}", re.S)
_COMMENT_RE = re.compile(r"\{#.*?#\}", re.S)
_ESCAPED_RE = re.compile(r"\{\{\s*([\"'])(\{\{|\}\})\1\s*\}\}")
_EXPR_RE = re.compile(r"\{\{([^{}\n]*?)\}\}")
_VAR_RE = re.compile(r"^[A-Za-z_]\w*(?:\.\w+)*$")
_CALL_OR_FILTER_RE = re.compile(r"^[A-Za-z_]\w*(?:\.\w+)*\s*[(|]")
_FRONT_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.S)


def _front_matter(text: str) -> dict:
    m = _FRONT_RE.match(text)
    if not m:
        return {}
    try:
        data = yaml.load(m.group(1), Loader=_ConfigLoader)  # noqa: S506
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def _lookup(path: str, scopes: list[dict]) -> Any:
    head, *rest = path.split(".")
    for scope in scopes:
        if head in scope:
            value = scope[head]
            for part in rest:
                if isinstance(value, dict) and part in value:
                    value = value[part]
                else:
                    value = None
                    break
            if value is not None:
                return value
    return None


def _expand_includes(text: str, ctx: MkdocsContext, depth: int = 0) -> str:
    def repl(m: re.Match) -> str:
        name = m.group(2)
        if depth >= MAX_INCLUDE_DEPTH:
            return ""
        for base in (ctx.docs_dir, ctx.config_dir):
            candidate = (base / name).resolve()
            if candidate.is_file() and candidate.is_relative_to(ctx.root):
                body = candidate.read_text(encoding="utf-8", errors="replace").rstrip("\n")
                return _expand_includes(body, ctx, depth + 1)
        log.debug("Jinja include not found, dropped: %s", name)
        return ""

    return _INCLUDE_RE.sub(repl, text)


_FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")


def _fence_flags(lines: list[str]) -> list[bool]:
    """Per line: True if it is inside a fenced code block or is a fence line.

    A fence line carrying an info string inside an open fence cannot close it
    (CommonMark), but in the docs it almost always means the previous fence was
    never closed, so it starts a new block instead of leaving the rest of the
    page marked as code.
    """
    flags: list[bool] = []
    fence: str | None = None
    for line in lines:
        m = _FENCE_LINE_RE.match(line)
        if m is None:
            flags.append(fence is not None)
            continue
        marker, info = m.group(1), m.group(2).strip()
        flags.append(True)
        if fence is None:
            fence = marker
        elif marker[0] == fence[0] and len(marker) >= len(fence):
            fence = None if not info else marker
    return flags


def _subst_line(line: str, scopes: list[dict], keep_unresolved: bool = False) -> str:
    removed = False

    def repl(m: re.Match) -> str:
        nonlocal removed
        expr = m.group(1).strip()
        if _VAR_RE.match(expr):
            value = _lookup(expr, scopes)
            if value is not None and not isinstance(value, (dict, list)):
                return str(value)
            if keep_unresolved:
                return m.group(0)
            removed = True
            return ""
        if _CALL_OR_FILTER_RE.match(expr):
            if keep_unresolved:
                return m.group(0)
            removed = True
            return ""
        return m.group(0)  # not a Jinja expression (e.g. Go templates): keep

    new = _EXPR_RE.sub(repl, line)
    if removed:
        lead = line[: len(line) - len(line.lstrip(" "))]
        body = new.lstrip(" ")
        body = re.sub(r"(?<=\S) {2,}(?=\S)", " ", body)
        body = re.sub(r" +([,.;:!?)])", r"\1", body)
        new = (lead + body).rstrip(" ")
    return new


def _render_segment(text: str, scopes: list[dict]) -> str:
    text = _COMMENT_RE.sub("", text)
    text = _BLOCK_TAG_RE.sub("", text)
    return "\n".join(_subst_line(ln, scopes) for ln in text.split("\n"))


def _render_outside_fences(text: str, scopes: list[dict]) -> str:
    """Full macro clean-up on prose; inside fences only known variables change."""
    lines = text.split("\n")
    flags = _fence_flags(lines)
    out: list[str] = []
    i = 0
    while i < len(lines):
        j = i
        while j < len(lines) and flags[j] == flags[i]:
            j += 1
        chunk = lines[i:j]
        if flags[i]:
            out.extend(_subst_line(ln, scopes, keep_unresolved=True) for ln in chunk)
        else:
            out.extend(_render_segment("\n".join(chunk), scopes).split("\n"))
        i = j
    return "\n".join(out)


def resolve_macros(text: str, ctx: MkdocsContext) -> str:
    """Substitute ``{{ var }}`` and drop Jinja that cannot be evaluated."""
    if "{{" not in text and "{%" not in text and "{#" not in text:
        return text
    page_vars: dict = {}
    for m in _SET_RE.finditer(text):
        page_vars[m.group(1)] = m.group(3)
    text = _expand_includes(text, ctx)
    for m in _SET_RE.finditer(text):
        page_vars[m.group(1)] = m.group(3)
    text = _SET_RE.sub("", text)

    meta = _front_matter(text)
    scopes = [page_vars, ctx.variables, {"page": {"meta": meta}, "config": ctx.config}]

    # Keep escaped braces and {% raw %} content out of substitution.
    literals: list[str] = []

    def stash(value: str) -> str:
        literals.append(value)
        return f"\x00{len(literals) - 1}\x00"

    text = _ESCAPED_RE.sub(lambda m: stash(m.group(2)), text)
    text = _RAW_RE.sub(lambda m: stash(m.group(1)), text)
    text = _render_outside_fences(text, scopes)
    return re.sub(r"\x00(\d+)\x00", lambda m: literals[int(m.group(1))], text)


# ---------------------------------------------------------------------------
# Admonitions and content tabs
# ---------------------------------------------------------------------------

_ADMON_RE = re.compile(r"^(?P<indent>[ \t]*)(?:!!!|\?\?\?\+?)[ \t]*(?P<rest>.*?)[ \t]*$")
_TAB_RE = re.compile(r"^(?P<indent>[ \t]*)===\+?[ \t]+\"(?P<title>[^\"]*)\"[ \t]*$")
_TITLE_RE = re.compile(r"\"([^\"]*)\"\s*$")
_ADMON_MODIFIERS = {"inline", "end"}


def _admonition_header(rest: str) -> str:
    title = None
    tm = _TITLE_RE.search(rest)
    if tm:
        title = tm.group(1).strip()
        rest = rest[: tm.start()]
    words = [w for w in rest.split() if w not in _ADMON_MODIFIERS]
    kind = words[0] if words else ""
    if kind.lower() == "admonition":
        kind = ""
    label = kind.capitalize()
    if not label:
        return title or ""
    if title and title.lower() != kind.lower():
        return f"{label}: {title}"
    return f"{label}:"


def _strip_indent(line: str, width: int) -> str:
    expanded = line.expandtabs(4)
    return expanded[width:] if expanded.strip() else ""


def _collect_body(lines: list[str], start: int, indent: int) -> tuple[list[str], int]:
    """Gather the indented body that follows a marker at ``indent`` columns."""
    body: list[str] = []
    i = start
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            body.append("")
            i += 1
            continue
        if len(line.expandtabs(4)) - len(line.expandtabs(4).lstrip()) >= indent + 4:
            body.append(line)
            i += 1
            continue
        break
    while body and not body[-1]:
        body.pop()
        i -= 1
    return body, i


def flatten_blocks(text: str) -> str:
    """Rewrite admonitions and ``=== "Tab"`` blocks as plain labelled text."""
    return "\n".join(_flatten_lines(text.split("\n")))


def _flatten_lines(lines: list[str]) -> list[str]:
    out: list[str] = []
    flags = _fence_flags(lines)
    i = 0
    while i < len(lines):
        line = lines[i]
        if flags[i]:
            out.append(line)
            i += 1
            continue
        am = _ADMON_RE.match(line)
        tm = None if am else _TAB_RE.match(line)
        if not (am or tm):
            out.append(line)
            i += 1
            continue
        m = am or tm
        indent = m.group("indent")
        width = len(indent.expandtabs(4))
        header = _admonition_header(am.group("rest")) if am else f"{tm.group('title')}:"
        body, i = _collect_body(lines, i + 1, width)
        if header:
            out.append(indent + header)
        dedented = [_strip_indent(b, width + 4) for b in body]
        out.extend(_indent_lines(_flatten_lines(dedented), indent))
    return out


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def render_text(text: str, ctx: MkdocsContext | None, source: str = "") -> str:
    """Return ``text`` with mkdocs build syntax resolved or flattened.

    ``source`` (the page path) is only used to say where a warning came from.
    """
    if ctx is None:
        return text
    ctx.current_source = source
    try:
        text = resolve_snippets(text, ctx)
        text = resolve_macros(text, ctx)
        return flatten_blocks(text)
    except Exception:  # never let one odd page break ingest
        log.exception("mkdocs rendering failed, using raw text")
        return text
