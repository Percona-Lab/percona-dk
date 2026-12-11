"""Tests for mkdocs source rendering. Inputs mirror real Percona docs patterns."""

from pathlib import Path

import pytest

from percona_dk.mkdocs_text import load_context, render_text


def _write(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


@pytest.fixture
def repo(tmp_path):
    _write(tmp_path, "mkdocs-base.yml", """
markdown_extensions:
  pymdownx.snippets:
    base_path: ["snippets", "docs/assets/fragments"]
  pymdownx.emoji:
    emoji_index: !!python/name:material.extensions.emoji.twemoji
plugins:
  macros:
    include_yaml:
      - 'variables.yml'
extra:
  edit_text: base
""")
    _write(tmp_path, "mkdocs.yml", "INHERIT: mkdocs-base.yml\nextra:\n  site: PS\n")
    _write(tmp_path, "variables.yml",
           "release: '8.4.13-13'\nvers: '8.4'\npcsm:\n  short: PCSM\ndate:\n  2_2_0: 2026-05-20\n")
    _write(tmp_path, "snippets/get-help-snip.md",
           "Review [Get help](get-help.md) for ways we can work with you.\n")
    _write(tmp_path, "snippets/sections.md",
           "intro\n--8<-- [start:images]\nimage list\n--8<-- [end:images]\n"
           "--8<-- [start:other]\nother list\n--8<-- [end:other]\n")
    _write(tmp_path, "snippets/loop-a.md", '--8<-- "loop-b.md"\n')
    _write(tmp_path, "snippets/loop-b.md", 'B text\n--8<-- "loop-a.md"\n')
    _write(tmp_path, "docs/assets/fragments/connect.txt", "connect to {{ pcsm.short }}\n")
    return tmp_path


def test_no_config_returns_none(tmp_path):
    assert load_context(tmp_path) is None
    assert render_text("!!! note\n    x", None) == "!!! note\n    x"


def test_config_inherit_extra_and_yaml_tags(repo):
    ctx = load_context(repo)
    assert ctx.variables["edit_text"] == "base"
    assert ctx.variables["site"] == "PS"
    assert ctx.variables["vers"] == "8.4"
    assert ctx.variables["date"]["2_2_0"] is not None
    assert [b.name for b in ctx.snippet_bases] == ["snippets", "fragments"]


def test_inline_snippet(repo):
    out = render_text('# T\n\n--8<--- "get-help-snip.md"\n\n## Next', load_context(repo))
    assert "Review [Get help](get-help.md)" in out
    assert "--8<--" not in out


def test_snippet_indent_preserved(repo):
    out = render_text('!!! note\n    --8<-- "get-help-snip.md"\n', load_context(repo))
    assert out.splitlines() == ["Note:", "Review [Get help](get-help.md) for ways we can work with you."]


def test_block_form(repo):
    out = render_text('--8<--\nget-help-snip.md\n--8<--\nafter', load_context(repo))
    assert out.splitlines()[0].startswith("Review [Get help]")
    assert out.endswith("after")


def test_section_and_line_range(repo):
    ctx = load_context(repo)
    assert render_text('--8<-- "sections.md:images"', ctx) == "image list"
    whole = render_text('--8<-- "sections.md"', ctx)
    assert "[start:" not in whole and "image list" in whole and "other list" in whole
    assert render_text('--8<-- "get-help-snip.md:1:1"', ctx).startswith("Review")


def test_missing_and_recursive_snippets_are_dropped(repo):
    ctx = load_context(repo)
    assert render_text('a\n--8<-- "nope.md"\nb', ctx) == "a\nb"
    out = render_text('--8<-- "loop-a.md"', ctx)
    assert "B text" in out
    assert "--8<--" not in out


def test_commented_snippet_dropped_and_traversal_blocked(repo):
    ctx = load_context(repo)
    assert render_text(';--8<-- "get-help-snip.md"\nx', ctx) == "x"
    assert render_text('--8<-- "../../../../etc/passwd"', ctx) == ""


def test_macros_substitute(repo):
    ctx = load_context(repo)
    assert render_text("Version {{ vers }} / {{release}} / {{pcsm.short}}", ctx) == \
        "Version 8.4 / 8.4.13-13 / PCSM"
    assert render_text("({{date.2_2_0}})", ctx) == "(2026-05-20)"


def test_macros_unresolvable_removed_cleanly(repo):
    ctx = load_context(repo)
    out = render_text("See {{ optionlink('a.b') }} for details {{ missing }}.", ctx)
    assert out == "See for details."
    assert render_text("{{ vers | upper }} x", ctx) == "x"


def test_go_templates_and_raw_kept(repo):
    ctx = load_context(repo)
    assert render_text("ip: {{.IPAddress}} {{ .Spec.Engine.Version }}", ctx) == \
        "ip: {{.IPAddress}} {{ .Spec.Engine.Version }}"
    assert render_text('{% raw %}{{ vers }}{% endraw %} {{"{{"}}x', ctx) == "{{ vers }} {{x"


def test_jinja_include_set_and_block_tags(repo):
    ctx = load_context(repo)
    assert render_text("{% include 'assets/fragments/connect.txt' %}", ctx) == "connect to PCSM"
    assert render_text("{% set cmd = 'oc' %}run {{cmd}}", ctx) == "run oc"


def test_page_meta_from_front_matter(repo):
    out = render_text("---\nversion: 7.0.40-22\n---\n# PSMDB {{ page.meta.version }}", load_context(repo))
    assert out.endswith("# PSMDB 7.0.40-22")


def test_admonitions(repo):
    ctx = load_context(repo)
    src = ('Intro\n\n!!! note "Careful now"\n    First line.\n\n    Second.\n\n'
           '!!! warning\n    Danger.\n\n??? example "Sample"\n    ```sql\n    SELECT 1;\n    ```\n\nEnd')
    out = render_text(src, ctx)
    assert out.splitlines() == [
        "Intro", "", "Note: Careful now", "First line.", "", "Second.", "",
        "Warning:", "Danger.", "", "Example: Sample", "```sql", "SELECT 1;", "```", "", "End"]


def test_admonition_variants(repo):
    ctx = load_context(repo)
    assert render_text('!!! note alert alert-primary "T"\n    b', ctx) == "Note: T\nb"
    assert render_text('???+ tip\n    b', ctx) == "Tip:\nb"
    assert render_text('!!! admonition "Plain title"\n    b', ctx) == "Plain title\nb"
    assert render_text('!!! note "Note"\n    b', ctx) == "Note:\nb"


def test_nested_and_list_indented_admonitions(repo):
    out = render_text('1. Step\n\n    !!! note\n        Inner\n\n        !!! tip\n            Deep\n', load_context(repo))
    assert "    Note:" in out and "    Inner" in out and "    Tip:" in out and "    Deep" in out


def test_admonition_syntax_inside_code_fence_untouched(repo):
    src = '```md\n!!! note\n    keep\n```'
    assert render_text(src, load_context(repo)) == src


def test_tabs(repo):
    src = '=== "Command line"\n\n    run it\n\n=== "Configuration file"\n\n    ```yaml\n    a: 1\n    ```\n'
    out = render_text(src, load_context(repo))
    assert "Command line:" in out and "Configuration file:" in out
    assert "\nrun it" in out and "```yaml\na: 1\n```" in out
    assert "===" not in out


def test_plain_text_unchanged(repo):
    src = "# Title\n\nSome text with a list:\n\n* a\n* b\n"
    assert render_text(src, load_context(repo)) == src


def test_collect_chunks_and_hashes_use_rendered_text(repo):
    from percona_dk import ingest

    _write(repo, "docs/page.md", '# Page\n\nRelease {{ release }}.\n\n!!! warning "Heads up"\n    Be careful.\n\n--8<-- "get-help-snip.md"\n')
    _write(repo, "docs/plain.md", "# Plain\n\nNothing special here, enough text to chunk.\n")
    chunks = ingest.collect_chunks("percona/psmysql-docs", repo, "8.4")
    page = " ".join(c["text"] for c in chunks if c["file_path"].endswith("page.md"))
    assert "8.4.13-13" in page and "Warning: Heads up" in page and "Review [Get help]" in page
    assert "{{" not in page and "!!!" not in page and "--8<--" not in page

    hashes = ingest._scan_file_hashes("percona/psmysql-docs", repo)
    import hashlib
    plain_raw = (repo / "docs/plain.md").read_bytes()
    assert hashes["docs/plain.md"] == hashlib.sha256(plain_raw).hexdigest()
    assert hashes["docs/page.md"] != hashlib.sha256((repo / "docs/page.md").read_bytes()).hexdigest()


def test_fenced_code_keeps_unresolved_macros_and_tags(repo):
    ctx = load_context(repo)
    src = ("Use {{ missing }} here.\n\n```yaml\n{% if x %}\nname: {{ foo }}\nrel: {{ release }}\n"
           "call: {{ f(1) }}\n{% endif %}\n```\n\nAfter {% if y %}tag")
    out = render_text(src, ctx)
    assert out == ("Use here.\n\n```yaml\n{% if x %}\nname: {{ foo }}\nrel: 8.4.13-13\n"
                   "call: {{ f(1) }}\n{% endif %}\n```\n\nAfter tag")


def test_tab_in_list_after_unclosed_fence(repo):
    # real shape from k8spg custom-extensions.md: an earlier fence is never closed,
    # the next fence opens with an info string
    src = ('3. Copy:\n\n    ```bash\n    docker cp a b\n\n### Upload\n\n1. Export:\n\n    ```bash\n    export A=1\n    ```\n\n'
           '        To encode:\n\n        === "in Linux"\n\n            For GNU/Linux:\n\n'
           '            ```bash\n            echo x | base64\n            ```\n\n'
           '        === "in macOS"\n\n            For Apple:\n')
    out = render_text(src, load_context(repo))
    assert "===" not in out
    assert "        in Linux:" in out and "        in macOS:" in out
    assert "        For GNU/Linux:" in out


def test_absolute_and_traversal_snippets_dropped(repo, caplog):
    ctx = load_context(repo)
    assert render_text('--8<-- "/etc/passwd"\nok', ctx, "p.md") == "ok"
    assert render_text('--8<-- "../../../etc/hostname"\nok', ctx, "p.md") == "ok"
    assert render_text('--8<-- "../mkdocs.yml"\nok', ctx, "p.md") == "ok"


def test_missing_snippet_warns_once_per_file(repo, caplog):
    ctx = load_context(repo)
    with caplog.at_level("WARNING", logger="percona_dk.mkdocs_text"):
        render_text('--8<-- "nope.md"', ctx, "a.md")
        render_text('--8<-- "nope.md"', ctx, "a.md")
        render_text('--8<-- "nope.md"', ctx, "b.md")
    msgs = [r.getMessage() for r in caplog.records if "not found" in r.getMessage()]
    assert len(msgs) == 2 and "a.md" in msgs[0] and "b.md" in msgs[1]


def test_python_name_tag_config_loads_without_importing(tmp_path):
    _write(tmp_path, "mkdocs.yml",
           "extra:\n  v: 1\nmarkdown_extensions:\n  - pymdownx.emoji:\n"
           "      emoji_index: !!python/name:os.system\n      x: !!python/object/apply:os.system ['touch /nonexistent/x']\n")
    ctx = load_context(tmp_path)
    assert ctx is not None and ctx.variables["v"] == 1


def test_broken_config_warns_and_does_not_abort(tmp_path, caplog):
    _write(tmp_path, "mkdocs.yml", "extra: [unclosed\n  : :\n")
    with caplog.at_level("WARNING", logger="percona_dk.mkdocs_text"):
        ctx = load_context(tmp_path)
    assert ctx is not None
    assert any("Cannot read" in r.getMessage() for r in caplog.records)
    assert render_text("# T\n\n!!! note\n    hi", ctx) == "# T\n\nNote:\nhi"


def test_hash_changes_only_for_pages_using_a_changed_snippet(repo):
    import hashlib

    from percona_dk import ingest
    _write(repo, "docs/uses.md", '# Uses\n\n--8<-- "get-help-snip.md"\n')
    _write(repo, "docs/other.md", "# Other\n\nPlain page text.\n")
    ingest._CTX_CACHE.clear()
    before = ingest._scan_file_hashes("percona/psmysql-docs", repo)
    _write(repo, "snippets/get-help-snip.md", "Changed help text.\n")
    after = ingest._scan_file_hashes("percona/psmysql-docs", repo)
    assert before["docs/uses.md"] != after["docs/uses.md"]
    assert before["docs/other.md"] == after["docs/other.md"] == \
        hashlib.sha256((repo / "docs/other.md").read_bytes()).hexdigest()


def test_render_version_is_part_of_rendered_hash(repo, monkeypatch):
    from percona_dk import ingest
    _write(repo, "docs/uses.md", '# Uses\n\n--8<-- "get-help-snip.md"\n')
    ingest._CTX_CACHE.clear()
    h1 = ingest._scan_file_hashes("percona/psmysql-docs", repo)["docs/uses.md"]
    monkeypatch.setattr(ingest, "RENDER_VERSION", 99)
    h2 = ingest._scan_file_hashes("percona/psmysql-docs", repo)["docs/uses.md"]
    assert h1 != h2


def test_snippet_file_name_may_contain_a_variable(repo):
    _write(repo, "snippets/RN8.4.13-13.md", "release body\n")
    assert render_text('--8<-- "RN{{release}}.md"', load_context(repo)) == "release body"
