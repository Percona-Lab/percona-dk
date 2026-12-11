"""Convert Perl POD (as embedded in Percona Toolkit's bin/pt-* scripts) to Markdown.

Pure Python, no dependencies. Only the POD regions of a script are read; the
Perl or shell code around them is dropped.
"""
import html.entities
import re
from pathlib import Path

_CMD_RE = re.compile(r"^=([A-Za-z]\w*)(?:[ \t]+(.*))?$", re.DOTALL)
_OPEN_RE = re.compile(r"([A-Z])(<+)")
_NUMBERED_RE = re.compile(r"^\d+\.?$")
_BULLETS = {"*", "-", "o", "•"}


def extract_pod(source: str) -> str:
    """Return only the POD regions of `source` (code between =cut and the next command dropped)."""
    out: list[str] = []
    in_pod = False
    prev_blank = True
    for line in source.splitlines():
        if not in_pod:
            if prev_blank and re.match(r"=[A-Za-z]", line) and not line.startswith("=cut"):
                in_pod = True
            else:
                prev_blank = not line.strip()
                continue
        if re.match(r"=cut\b", line):
            in_pod = False
            prev_blank = False
            out.append("")
            continue
        out.append(line)
    return "\n".join(out)


# --- inline formatting codes -------------------------------------------------

def _entity(name: str) -> str:
    name = name.strip()
    if name.startswith("0x"):
        return chr(int(name[2:], 16))
    if name.startswith("0") and name[1:].isdigit():
        return chr(int(name, 8))
    if name.isdigit():
        return chr(int(name))
    if name == "verbar":
        return "|"
    if name == "sol":
        return "/"
    cp = html.entities.name2codepoint.get(name)
    return chr(cp) if cp else f"&{name};"


def _find_close(text: str, start: int, n: int) -> int:
    """Index of the closing delimiter for a code whose content starts at `start`, or -1."""
    if n > 1:
        m = re.compile(r"\s" + ">" * n).search(text, start)
        return m.start() if m else -1
    depth = 0
    i = start
    while i < len(text):
        m = _OPEN_RE.match(text, i)
        if m and len(m.group(2)) == 1:
            depth += 1
            i = m.end()
            continue
        if text[i] == ">":
            if depth == 0:
                return i
            depth -= 1
        i += 1
    return -1


def _plain(text: str) -> str:
    return _inline(text, plain=True)


def _link(content: str) -> str:
    inner = _plain(content)
    if "|" in inner:
        label, target = inner.split("|", 1)
        if re.match(r"\w+://", target):
            return f"[{label}]({target})"
        return label
    if re.match(r"\w+://", inner):
        return f"<{inner}>"
    if inner.startswith('"') and inner.endswith('"') and inner[1:-1].startswith("-"):
        return f"`{inner[1:-1]}`"
    if inner.startswith("--"):
        return f"`{inner}`"
    return inner.replace("/", " ").replace('"', "") if "/" in inner else inner


def _code(letter: str, content: str, plain: bool) -> str:
    if letter == "E":
        return _entity(content)
    if letter in ("X", "Z"):
        return ""
    if letter == "L":
        return _link(content)
    if letter == "S":
        return _inline(content, plain=plain).replace(" ", " ")
    inner = _inline(content, plain=True)
    if plain or not inner:
        return inner
    if letter == "B":
        return f"**{_inline(content)}**"
    if letter == "I":
        return f"*{_inline(content)}*"
    if letter in ("C", "F"):
        fence = "``" if "`" in inner else "`"
        return f"{fence}{inner}{fence}"
    return inner


def _inline(text: str, plain: bool = False) -> str:
    out: list[str] = []
    i = 0
    while i < len(text):
        m = _OPEN_RE.match(text, i)
        if not m:
            out.append(text[i])
            i += 1
            continue
        n = len(m.group(2))
        start = m.end() + (1 if n > 1 else 0)
        end = _find_close(text, start, n)
        if end == -1:
            out.append(text[i])
            i += 1
            continue
        content = text[start:end]
        out.append(_code(m.group(1), content.strip() if n > 1 else content, plain))
        i = end + (n + 1 if n > 1 else 1)
    return "".join(out)


# --- block structure -----------------------------------------------------------

def _paragraphs(pod: str) -> list[str]:
    paras: list[str] = []
    cur: list[str] = []
    for line in pod.splitlines():
        if line.strip():
            cur.append(line)
        elif cur:
            paras.append("\n".join(cur))
            cur = []
    if cur:
        paras.append("\n".join(cur))
    return paras


def _fence(lines: list[str], indent: str) -> list[str]:
    body = "\n".join(lines)
    mark = "~~~~" if "```" in body else "```"
    return [f"{indent}{mark}", *(f"{indent}{ln}" if ln else "" for ln in lines), f"{indent}{mark}"]


def _dedent(paras: list[str]) -> list[str]:
    lines: list[str] = []
    for n, p in enumerate(paras):
        if n:
            lines.append("")
        lines.extend(ln.expandtabs(8).rstrip() for ln in p.splitlines())
    indents = [len(ln) - len(ln.lstrip()) for ln in lines if ln.strip()]
    cut = min(indents) if indents else 0
    return [ln[cut:] for ln in lines]


_LEAD_RE = re.compile(r"^(\*|-|o|\u2022|\d+\.?)(?:\s+(.*))?$", re.DOTALL)


def _item_marker(text: str) -> tuple[str, str]:
    """(marker, inline text) for an =item argument; a plain-text item is a bold lead-in."""
    text = text.strip()
    m = _LEAD_RE.match(text)
    if m:
        lead = m.group(1)
        marker = f"{lead.rstrip('.')}. " if lead[0].isdigit() else "- "
        return marker, _inline(m.group(2) or "")
    return "- ", f"**{_plain(text)}**" if text else ""


def pod_to_markdown(pod: str, title: str | None = None) -> str:
    """Convert POD text to Markdown. With `title`, the NAME section becomes the h1 `# title`."""
    out: list[str] = []
    depth = 0           # number of open =over blocks that have shown an item
    overs: list[bool] = []
    verbatim: list[str] = []
    skip_until: str | None = None
    pending: tuple[str, str, str] | None = None   # bullet/number item awaiting its text

    def indent() -> str:
        return "  " * depth

    def flush_pending() -> None:
        nonlocal pending
        if pending:
            out.extend([f"{pending[0]}{pending[1].rstrip()}", ""])
            pending = None

    def flush_verbatim() -> None:
        if verbatim:
            flush_pending()
            out.extend(_fence(_dedent(verbatim), indent()))
            out.append("")
            verbatim.clear()

    for para in _paragraphs(pod):
        cmd = _CMD_RE.match(para.split("\n", 1)[0]) if para.startswith("=") else None
        if skip_until is not None:
            if cmd and cmd.group(1) == "end" and (cmd.group(2) or "").split()[:1] == [skip_until]:
                skip_until = None
            continue
        if cmd:
            flush_verbatim()
            flush_pending()
            name, arg = cmd.group(1), (cmd.group(2) or "").strip()
            if name == "begin":
                skip_until = arg.split()[0] if arg else ""
            elif name in ("head1", "head2", "head3", "head4"):
                text = _plain(arg)
                if name == "head1":
                    is_name = title and text.strip().upper() == "NAME"
                    out.extend([f"# {title}" if is_name else f"## {text}", ""])
                else:
                    level = {"head2": "###", "head3": "####", "head4": "####"}[name]
                    out.extend([f"{level} {text}", ""])
                depth, overs = 0, []
            elif name == "over":
                overs.append(False)
            elif name == "item":
                pending = None
                if overs and not overs[-1]:
                    overs[-1] = True
                    depth += 1
                pad = "  " * max(depth - 1, 0)
                marker, text = _item_marker(arg)
                if text.startswith("**"):
                    out.extend([f"{pad}{marker}{text}", ""])
                else:
                    pending = (pad, marker, text)
                    if text:
                        out.extend([f"{pad}{marker}{text}", ""])
                        pending = None
            elif name == "back":
                if overs:
                    if overs.pop():
                        depth -= 1
            # =pod, =cut, =for, =encoding, =end, unknown: ignored
            continue
        if para[:1] in (" ", "\t"):
            verbatim.append(para)
            continue
        flush_verbatim()
        text = _inline(" ".join(ln.strip() for ln in para.split("\n")))
        if pending:
            out.extend([f"{pending[0]}{pending[1]}{text}", ""])
            pending = None
        else:
            out.extend([f"{indent()}{text}", ""])
    flush_verbatim()
    flush_pending()
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"


# --- script files --------------------------------------------------------------

def is_pod_script(path: Path) -> bool:
    """True for an extension-less file in a `bin` directory that contains POD."""
    if path.suffix or path.parent.name != "bin" or path.is_symlink() or not path.is_file():
        return False
    try:
        head = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(re.search(r"^=head1\b", head, re.MULTILINE))


def load_doc_text(path: Path) -> str:
    """Text of a doc file; POD scripts are converted to Markdown, everything else is read as is."""
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix or path.parent.name != "bin" or not re.search(r"^=head1\b", text, re.MULTILINE):
        return text
    return pod_to_markdown(extract_pod(text), title=path.name)
