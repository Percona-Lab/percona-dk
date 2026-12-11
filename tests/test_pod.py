"""POD -> Markdown conversion and its use in ingest."""
import re
import time
from pathlib import Path

import pytest

from percona_dk import ingest
from percona_dk.pod import extract_pod, is_pod_script, load_doc_text, pod_to_markdown


def md(pod: str, title: str | None = None) -> str:
    return pod_to_markdown(pod, title=title)


def test_extract_pod_ignores_perl_code():
    src = (
        "#!/usr/bin/env perl\nuse strict;\nmy $x = 1;\n\n"
        "=pod\n\n=head1 NAME\n\nfoo - bar\n\n=cut\n\nprint 'hi';\n"
        "\n=head1 AFTER\n\ntext\n\n=cut\n\nsub x { 1 }\n"
    )
    pod = extract_pod(src)
    assert "use strict" not in pod and "print 'hi'" not in pod and "sub x" not in pod
    assert "foo - bar" in pod and "AFTER" in pod


def test_headings_and_title():
    out = md("=head1 NAME\n\nfoo - bar\n\n=head1 OPTIONS\n\n=head2 Sub\n\nx\n\n=head3 Deep\n\ny\n", title="foo")
    lines = out.splitlines()
    assert lines[0] == "# foo"
    assert "## OPTIONS" in lines and "### Sub" in lines and "#### Deep" in lines
    assert "## NAME" not in lines


def test_option_items_and_paragraphs():
    out = md("=over\n\n=item --max-lag=m\n\nType: time; default 1s\n\nPause when lag exceeds.\n\n=back\n")
    assert "- **--max-lag=m**" in out
    assert "  Type: time; default 1s" in out
    assert "  Pause when lag exceeds." in out


def test_bullet_and_numbered_items():
    out = md("=over\n\n=item *\n\nfirst\n\n=item 2.\n\nsecond\n\n=back\n")
    assert "- first" in out
    assert "2. second" in out


def test_nested_lists_indent():
    out = md("=over\n\n=item a\n\n=over\n\n=item b\n\ntext b\n\n=back\n\n=back\n")
    assert "- **a**" in out
    assert "  - **b**" in out
    assert "    text b" in out


def test_verbatim_becomes_fence_and_merges():
    out = md("Run:\n\n  pt-kill --busy-time 60\n\n  pt-kill --print\n\nDone.\n")
    assert "```\npt-kill --busy-time 60\n\npt-kill --print\n```" in out
    assert out.rstrip().endswith("Done.")


def test_verbatim_in_list_is_indented():
    out = md("=over\n\n=item x\n\n  code here\n\n=back\n")
    assert "  ```\n  code here\n  ```" in out


def test_inline_codes():
    out = md("Use B<bold> and I<ital> and C<code> in F<file.txt> X<idx>end Z<>.\n")
    assert out.strip() == "Use **bold** and *ital* and `code` in `file.txt` end ."


def test_multi_angle_code():
    out = md("See C<< $a->b >> and C<<< x >> y >>> ok.\n")
    assert "`$a->b`" in out and "`x >> y`" in out


def test_nested_codes_and_entities():
    out = md("B<I<both>> E<lt>tag E<gt> E<amp> E<0x41> E<66> E<verbar> E<sol>\n")
    assert out.startswith("***both***")
    assert "<tag > & A B | /" in out


def test_links():
    out = md(
        'L<"--max-lag"> L<"BUGS"> L<text|http://x.org/a> L<http://y.org> '
        'L<perlfunc/open> L<DSN OPTIONS/"Section">\n'
    )
    assert "`--max-lag`" in out
    assert '"BUGS"' in out
    assert "[text](http://x.org/a)" in out
    assert "<http://y.org>" in out
    assert "perlfunc open" in out
    assert "DSN OPTIONS Section" in out


def test_begin_end_for_skipped():
    out = md("a\n\n=begin html\n\n<b>x</b>\n\n=end html\n\n=for comment ignore\n\nb\n\n=encoding utf8\n\nc\n")
    assert "<b>" not in out and "comment" not in out and "utf8" not in out
    assert "a" in out and "b" in out and "c" in out


def test_fence_guard_when_backticks_in_code():
    out = md("  echo ```\n")
    assert "~~~~" in out


def test_is_pod_script_and_load(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool = bin_dir / "pt-x"
    tool.write_text("#!/usr/bin/perl\nuse strict;\n\n=pod\n\n=head1 NAME\n\npt-x - does x\n\n=cut\n")
    plain = bin_dir / "helper"
    plain.write_text("#!/bin/sh\necho hi\n")
    assert is_pod_script(tool) and not is_pod_script(plain)
    assert not is_pod_script(tmp_path / "README.md")
    text = load_doc_text(tool, "bin/pt-x")
    assert text.startswith("# pt-x") and "does x" in text and "use strict" not in text
    assert load_doc_text(tmp_path / "bin" / "helper", "bin/helper") == "#!/bin/sh\necho hi\n"


def test_ingest_collects_pod_chunks(tmp_path: Path):
    repo = tmp_path / "r"
    (repo / "bin").mkdir(parents=True)
    (repo / "docs").mkdir()
    (repo / "docs" / "index.rst").write_text("Title\n=====\n\nhello\n")
    (repo / "bin" / "pt-kill").write_text(
        "#!/usr/bin/perl\n\n=pod\n\n=head1 NAME\n\npt-kill - Kill queries.\n\n"
        "=head1 OPTIONS\n\n=over\n\n=item --busy-time=m\n\nKill longer than this.\n\n=back\n\n=cut\n"
    )
    (repo / "bin" / "pt-old").symlink_to("pt-kill")
    (repo / "bin" / "notes.sh").write_text("#!/bin/sh\n")
    chunks = ingest.collect_chunks("percona/percona-toolkit", repo)
    urls = {c["page_url"] for c in chunks}
    assert "https://docs.percona.com/percona-toolkit/pt-kill.html" in urls
    assert not any("pt-old" in u or "notes" in u for u in urls)
    kill = [c for c in chunks if c["file_path"] == "bin/pt-kill"]
    assert any("--busy-time" in c["text"] for c in kill)
    assert {"bin/pt-kill": 1}.keys() <= set(ingest._scan_file_hashes("percona/percona-toolkit", repo))
    assert "bin/pt-old" not in ingest._scan_file_hashes("percona/percona-toolkit", repo)


FIXTURE = Path(__file__).parent / "fixtures" / "pt-mini"


@pytest.mark.parametrize("name", ["089", "0xZZ", "0x110000", "99999999999", "", "0", "0xD800", "nosuch"])
def test_malformed_entities_do_not_crash(name):
    out = md(f"a E<{name}> b\n")
    assert out.strip() == "a  b" or out.strip().startswith("a")
    assert "\x00" not in out and "&;" not in out


def test_single_angle_code_keeps_arrow():
    assert "`$a->b`" in md("C<$a->b>\n")


def test_unclosed_openers_are_linear():
    start = time.monotonic()
    md("B<x " * 3000 + "\n")
    md("C<< x " * 3000 + "\n")
    md("B<" * 200 + "x" + ">" * 200 + "\n")
    assert time.monotonic() - start < 1.5


def test_hash_in_verbatim_is_not_a_heading():
    pod = "=head1 NAME\n\npt-x - y\n\n=head1 USAGE\n\n  # comment\n  pt-x --go\n\n=head1 END\n\nz\n"
    chunks = ingest.chunk_markdown(md(pod, title="pt-x"), "percona/percona-toolkit", "bin/pt-x", fence_aware=True)
    assert [c["heading_hierarchy"][-1] for c in chunks] == ["pt-x", "USAGE", "END"]
    assert "# comment" in chunks[1]["text"]
    plain = ingest.chunk_markdown(md(pod, title="pt-x"), "percona/percona-toolkit", "bin/pt-x")
    assert len(plain) > len(chunks)  # default behaviour for .md files is unchanged


def test_fixture_script_has_no_perl_outside_fences():
    text = load_doc_text(FIXTURE, "bin/pt-mini")
    outside = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    for needle in ("use strict", "sub ", "my $", "print \"done"):
        assert needle not in outside
    assert "# pt-mini" in text and "`--bar`" in text and "# a shell comment" in text
    chunks = ingest.chunk_file(FIXTURE, "percona/percona-toolkit", "bin/pt-mini")
    assert {c["heading_hierarchy"][-1] for c in chunks} == {"pt-mini", "SYNOPSIS", "OPTIONS"}


def _toolkit_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "bin").mkdir(parents=True)
    (repo / "bin" / "pt-mini").write_text(FIXTURE.read_text())
    (repo / "bin" / "pt-gone").write_text(FIXTURE.read_text())
    return repo


def test_pod_hash_ignores_perl_only_changes(tmp_path):
    slug = "percona/percona-toolkit"
    repo = _toolkit_repo(tmp_path)
    before = ingest._scan_file_hashes(slug, repo)
    script = repo / "bin" / "pt-mini"
    script.write_text(script.read_text().replace("my $x = 1;", "my $x = 2; # tweak"))
    assert ingest._scan_file_hashes(slug, repo) == before
    script.write_text(script.read_text().replace("Do foo.", "Do foo well."))
    after = ingest._scan_file_hashes(slug, repo)
    assert after["bin/pt-mini"] != before["bin/pt-mini"]
    assert after["bin/pt-gone"] == before["bin/pt-gone"]


def test_removed_tool_disappears_from_hashes(tmp_path):
    slug = "percona/percona-toolkit"
    repo = _toolkit_repo(tmp_path)
    before = ingest._scan_file_hashes(slug, repo)
    (repo / "bin" / "pt-gone").unlink()
    after = ingest._scan_file_hashes(slug, repo)
    assert [p for p in before if p not in after] == ["bin/pt-gone"]


def test_only_top_level_bin_is_pod(tmp_path):
    f = tmp_path / "other" / "bin" / "x"
    f.parent.mkdir(parents=True)
    f.write_text(FIXTURE.read_text())
    assert load_doc_text(f, "other/bin/x") == FIXTURE.read_text()
    assert load_doc_text(f) == FIXTURE.read_text()


def test_build_page_url_bin_prefix_only_for_pod_repos():
    assert ingest._build_page_url("percona/percona-toolkit", "bin/pt-kill") == \
        "https://docs.percona.com/percona-toolkit/pt-kill.html"
    assert "/bin/" in ingest._build_page_url("percona/unmapped-repo", "bin/pt-kill")


def test_collect_chunks_skips_file_that_fails(tmp_path, monkeypatch):
    repo = _toolkit_repo(tmp_path)
    real = ingest.load_doc_text

    def flaky(path, rel=None):
        if path.name == "pt-gone":
            raise ValueError("boom")
        return real(path, rel)

    monkeypatch.setattr(ingest, "load_doc_text", flaky)
    chunks = ingest.collect_chunks("percona/percona-toolkit", repo)
    assert {c["file_path"] for c in chunks} == {"bin/pt-mini"}


def test_failed_file_is_reported_and_forgotten(tmp_path, monkeypatch):
    slug = "percona/percona-toolkit"
    repo = _toolkit_repo(tmp_path)
    real = ingest.load_doc_text

    def flaky(path, rel=None):
        # Hashing sees the file fine; chunking later fails for pt-gone.
        if path.name == "pt-gone" and flaky.calls:
            raise ValueError("boom")
        flaky.calls += 1 if path.name == "pt-gone" else 0
        return real(path, rel)

    flaky.calls = 0
    monkeypatch.setattr(ingest, "load_doc_text", flaky)
    hashes = ingest._scan_file_hashes(slug, repo)
    assert "bin/pt-gone" in hashes
    failed: list[str] = []
    ingest.collect_chunks(slug, repo, failed=failed)
    assert failed == ["bin/pt-gone"]
    ingest._drop_failed(hashes, failed)
    assert set(hashes) == {"bin/pt-mini"}   # missing from saved state -> "changed" next run


def test_hash_falls_back_to_raw_bytes_when_conversion_fails(tmp_path, monkeypatch):
    repo = _toolkit_repo(tmp_path)

    def boom(path, rel=None):
        raise ValueError("boom")

    monkeypatch.setattr(ingest, "load_doc_text", boom)
    hashes = ingest._scan_file_hashes("percona/percona-toolkit", repo)
    assert set(hashes) == {"bin/pt-mini", "bin/pt-gone"}
