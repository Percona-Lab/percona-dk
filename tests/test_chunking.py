import hashlib

from percona_dk.ingest import (
    MAX_CHUNK_CHARS,
    chunk_markdown,
    chunk_rst,
    split_text,
)


def _paras(n: int, width: int = 300) -> list[str]:
    return [f"para{i:03d} " + ("x" * width) for i in range(n)]


def test_short_text_single_part():
    assert split_text("## Title\n\nshort body") == ["## Title\n\nshort body"]


def test_long_text_all_content_kept():
    paras = _paras(33)  # ~10,000 chars
    text = "## Options\n\n" + "\n\n".join(paras)
    assert len(text) > 9_500
    parts = split_text(text, max_chars=1000, overlap=200)
    assert len(parts) > 1
    heading = "## Options"
    for p in parts:
        assert len(p) <= 1000 + 200 + len(heading)
    for para in paras:
        assert any(para in p for p in parts)
    for p in parts[1:]:
        assert p.startswith(heading + "\n")


def test_no_heading_no_prefix():
    parts = split_text("\n\n".join(_paras(10)), max_chars=1000, overlap=100)
    assert len(parts) > 1
    assert parts[1].startswith("para") or "para" in parts[1][:120]
    assert not parts[1].startswith("#")


def test_rst_heading_prefix_is_title_and_underline():
    text = "My Title\n--------\n\n" + "\n\n".join(_paras(10))
    parts = split_text(text, max_chars=1000, overlap=100)
    assert parts[1].startswith("My Title\n--------\n")


def test_code_fence_not_split():
    fence = "```sql\n" + "\n".join(f"SELECT {i};" for i in range(150))[:1400] + "\n```"
    assert 1400 < len(fence) < 1600
    text = "## Q\n\n" + ("a" * 800) + "\n\n" + fence + "\n\n" + ("b" * 800)
    parts = split_text(text, max_chars=2000, overlap=100)
    assert any(fence in p for p in parts)


def test_blank_lines_inside_fence_do_not_split():
    fence = "```\nline1\n\nline2\n\nline3\n```"
    text = "## Q\n\n" + ("a" * 900) + "\n\n" + fence + "\n\n" + ("b" * 900)
    parts = split_text(text, max_chars=1000, overlap=50)
    assert any(fence in p for p in parts)


def test_table_not_split():
    rows = "\n".join(f"| opt{i} | desc {i} |" for i in range(30))
    table = "| a | b |\n|---|---|\n" + rows
    text = "## T\n\n" + ("a" * 800) + "\n\n" + table + "\n\n" + ("b" * 800)
    parts = split_text(text, max_chars=len(table) + 300, overlap=50)
    assert any(table in p for p in parts)


def test_oversized_block_split_at_line_boundaries():
    rows = "\n".join(f"| opt{i} | desc {i} |" for i in range(200))
    parts = split_text("## T\n\n" + rows, max_chars=1000, overlap=0)
    assert len(parts) > 1
    for p in parts:
        assert len(p) <= 1000 + len("## T")
    joined = "\n".join(parts)
    for i in range(200):
        assert f"| opt{i} | desc {i} |" in joined


def test_single_overlong_line_is_hard_split():
    parts = split_text("y" * 5000, max_chars=1000, overlap=0)
    assert len(parts) >= 5
    assert sum(len(p) for p in parts) >= 5000


def test_part_zero_id_unchanged():
    from percona_dk import ingest

    chunk = {
        "text": "## Short\n\nbody", "source_repo": "percona/x", "version": "8.4",
        "file_path": "a.md", "heading_hierarchy": ["Short"], "page_url": "u", "part": 0,
    }
    captured = {}

    class Coll:
        def upsert(self, ids, documents, metadatas):
            captured["ids"] = ids
            captured["meta"] = metadatas

    ingest._upsert_chunks(Coll(), [chunk])
    key = f"percona/x:8.4:a.md:{chunk['text'][:500]}"
    assert captured["ids"] == [hashlib.sha256(key.encode()).hexdigest()]
    assert captured["meta"][0]["part"] == 0

    later = dict(chunk, part=2)
    captured.clear()
    ingest._upsert_chunks(Coll(), [later])
    assert captured["ids"] == [hashlib.sha256((key + "#p2").encode()).hexdigest()]
    assert captured["meta"][0]["part"] == 2


def test_chunk_markdown_emits_parts():
    body = "\n\n".join(_paras(40))
    md = f"# Page\n\nintro\n\n## Big\n\n{body}\n\n## Small\n\nok\n"
    chunks = chunk_markdown(md, "percona/x", "p.md", "8.4")
    big = [c for c in chunks if c["heading_hierarchy"] == ["Page", "Big"]]
    assert len(big) > 1
    assert [c["part"] for c in big] == list(range(len(big)))
    assert len({c["page_url"] for c in big}) == 1
    assert all(len(c["text"]) <= MAX_CHUNK_CHARS + 200 + len("## Big") for c in big)
    assert all(c["part"] == 0 for c in chunks if c not in big)
    assert any("para039" in c["text"] for c in big)


def test_chunk_markdown_no_heading_long_text_split():
    chunks = chunk_markdown("\n\n".join(_paras(40)), "percona/x", "p.md")
    assert len(chunks) > 1
    assert any("para039" in c["text"] for c in chunks)


def test_chunk_rst_emits_parts():
    body = "\n\n".join(_paras(40))
    rst = f"Big\n===\n\n{body}\n"
    chunks = chunk_rst(rst, "percona/x", "p.rst")
    assert len(chunks) > 1
    assert [c["part"] for c in chunks] == list(range(len(chunks)))
    assert any("para039" in c["text"] for c in chunks)


def test_part_zero_is_verbatim_prefix_and_id_matches_old_slice():
    text = (
        "## H\n```\ncode\n```\n   \n" + "short one" + "\n\n\n\n" + "short two"
        + "\n\n\n" + "\n\n".join(_paras(12))
    )
    parts = split_text(text, max_chars=1000, overlap=100)
    assert len(parts) > 1
    assert text.startswith(parts[0])
    assert parts[0][:500] == text[:500]
