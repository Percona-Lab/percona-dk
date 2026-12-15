import json

import pytest

from percona_dk.eval import backends
from percona_dk.eval.backends import McpBackend, RestBackend, parse_mcp_text
from percona_dk.eval.golden import GoldenItem, load_golden, url_matches
from percona_dk.eval.metrics import Hit, score

BASE = "https://docs.percona.com"


def _item(id_, expected, version=None, repo="percona/pxb-docs", kind="howto"):
    return GoldenItem(
        id=id_, query="q", version=version, repo=repo, kind=kind, expected=expected
    )


def test_url_matches_ignores_host_and_suffix():
    exp = "/percona-xtrabackup/8.4/create-incremental-backup"
    base = f"{BASE}/percona-xtrabackup/8.4/create-incremental-backup"
    assert url_matches(base + ".html", exp)
    assert url_matches(base + ".md", exp)
    assert not url_matches(
        f"{BASE}/percona-xtrabackup/latest/create-incremental-backup.html", exp
    )


def test_url_matches_index_forms():
    assert url_matches(f"{BASE}/postgresql/17/", "/postgresql/17/index.html")
    assert url_matches(f"{BASE}/postgresql/17/index.html", "/postgresql/17/")


def _write(tmp_path, lines):
    p = tmp_path / "g.jsonl"
    p.write_text("\n".join(json.dumps(x) if isinstance(x, dict) else x for x in lines))
    return p


GOOD = {
    "id": "a",
    "query": "q",
    "version": "8.4",
    "repo": "percona/pxb-docs",
    "kind": "howto",
    "expected": ["/x/8.4/a.html"],
}


def test_load_golden_rejects_bad_row(tmp_path):
    bad = {k: v for k, v in GOOD.items() if k != "expected"}
    p = _write(tmp_path, [GOOD, bad])
    with pytest.raises(ValueError, match="line 2"):
        load_golden(p)


def test_load_golden_only_repos(tmp_path):
    other = {**GOOD, "id": "b", "repo": "percona/pmm-doc"}
    p = _write(tmp_path, [GOOD, other])
    items = load_golden(p, only_repos={"percona/pmm-doc"})
    assert [i.id for i in items] == ["b"]
    assert len(load_golden(p)) == 2


def _hit(path, version=None, repo="percona/pxb-docs"):
    return Hit(url=BASE + path, version=version, source_repo=repo)


def test_score_recall_and_mrr():
    a = _item("a", ["/p/a.html"])
    b = _item("b", ["/p/b.html"])
    runs = [
        ([_hit("/p/x.html"), _hit("/p/a.html"), _hit("/p/y.html")], 0.1),
        ([_hit("/p/x.html")], 0.1),
    ]
    r = score([a, b], runs)
    assert r.recall_at_3 == 0.5
    assert r.recall_at_10 == 0.5
    assert r.mrr == 0.25
    assert r.by_repo == {"percona/pxb-docs": 0.5}
    assert "recall" in r.to_markdown().lower()
    assert r.to_json()["n"] == 2


def test_score_wrong_version_and_community_share():
    item = _item("a", ["/p/a.html"], version="8.4")
    hits = [
        _hit("/p/a.html", "8.4"),
        _hit("/p/b.html", "8.0"),
        _hit("/f/1", None, repo="percona-forums"),
    ]
    r = score([item], [(hits, 0.1)])
    assert r.wrong_version_rate == 1.0
    assert r.community_top3_share == pytest.approx(1 / 3)


def test_community_share_skips_error_items():
    err = _item("e", ["/p/a.html"], kind="error")
    r = score([err], [([_hit("/f/1", repo="percona-forums")] * 3, 0.1)])
    assert r.community_top3_share == 0.0


def test_percentiles():
    items = [_item(str(i), ["/p/a.html"]) for i in range(20)]
    runs = [([], 0.1)] * 19 + [([], 2.0)]
    r = score(items, runs)
    assert r.p50_s == 0.1
    assert r.p95_s == 2.0


def test_rest_backend_parses_results(monkeypatch):
    payload = {
        "query": "q",
        "results": [
            {"page_url": BASE + "/a.html", "version": "8.4", "source_repo": "r1"},
            {"page_url": BASE + "/b.html", "version": None, "source_repo": "r2"},
        ],
        "suggestion": None,
    }
    seen = {}

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return payload

    def fake_post(url, json=None, timeout=None, **kw):
        seen["url"], seen["json"] = url, json
        return Resp()

    monkeypatch.setattr(backends.requests, "post", fake_post)
    hits = RestBackend("http://x:8000/").search("q", "8.4", 10)
    assert seen["url"] == "http://x:8000/search"
    assert seen["json"] == {"query": "q", "top_k": 10, "version": "8.4"}
    assert [(h.url, h.version, h.source_repo) for h in hits] == [
        (BASE + "/a.html", "8.4", "r1"),
        (BASE + "/b.html", None, "r2"),
    ]


MCP_TEXT = """### Result 1 (relevance: 0.9)
**Source:** percona/pxb-docs - `docs/a.md`
**Version:** 8.4
**Section:** A
**URL:** https://docs.percona.com/percona-xtrabackup/8.4/a.html

body one

---
### Result 2 (relevance: 0.8)
**Source:** percona-forums - `t/1`
**Section:** B
**URL:** https://forums.percona.com/t/1

body two
"""


def test_mcp_backend_extracts_urls():
    hits = parse_mcp_text(MCP_TEXT)
    assert [h.url for h in hits] == [
        "https://docs.percona.com/percona-xtrabackup/8.4/a.html",
        "https://forums.percona.com/t/1",
    ]
    assert hits[0].version == "8.4" and hits[0].source_repo == "percona/pxb-docs"
    assert hits[1].version is None and hits[1].source_repo == "percona-forums"


def test_mcp_text_fallback_any_url():
    hits = parse_mcp_text("see https://a.example/x and https://b.example/y.")
    assert [h.url for h in hits] == ["https://a.example/x", "https://b.example/y"]


def test_mcp_backend_constructor_defaults():
    b = McpBackend("https://x/mcp")
    assert b.tool == "search_percona_docs" and b.query_arg == "query"
