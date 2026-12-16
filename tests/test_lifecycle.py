"""Tests for percona_dk.lifecycle: product versions from versions.json."""

import json

import pytest
import requests

from percona_dk import lifecycle
from percona_dk.lifecycle import VersionInfo

SAMPLE = [
    {"version": "9.7", "title": "9.7 (LATEST)", "aliases": []},
    {"version": "8.4", "title": "8.4", "aliases": []},
    {"version": "8.0", "title": "8.0 (EOL)", "aliases": []},
]
URL_MAP = {
    "percona/psmysql-docs": ("percona-server", None),
    "percona/pxb-docs": ("percona-xtrabackup", None),
    "percona/pbm-docs": ("percona-backup-mongodb", ""),
}


def test_parse_status():
    got = {v.version: v.status for v in lifecycle.parse_versions_json(SAMPLE)}
    assert got == {"9.7": "latest", "8.4": "supported", "8.0": "eol"}


def test_eol_title_beats_latest_alias():
    got = lifecycle.parse_versions_json(
        [{"version": "1", "title": "1 (EOL)", "aliases": ["latest"]}])
    assert got[0].status == "eol"


def test_parse_latest_alias():
    # PBM marks its newest release with the "latest" alias, not in the title.
    data = [{"version": "2.17.0", "title": "2.17", "aliases": ["latest"]},
            {"version": "2.16.0", "title": "2.16", "aliases": []}]
    got = lifecycle.parse_versions_json(data)
    assert [v.status for v in got] == ["latest", "supported"]


def test_parse_skips_malformed():
    assert lifecycle.parse_versions_json([{"title": "x"}, "junk", {"version": "1"}]) == [
        VersionInfo("1", "supported", False)]


def test_indexed_flag():
    got = lifecycle.parse_versions_json(SAMPLE, indexed=["8.0", "8.4"])
    assert {v.version: v.indexed for v in got} == {"9.7": False, "8.4": True, "8.0": True}


def _resp(payload, status=200):
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(payload).encode()
    return r


def test_fetch_failure_keeps_previous(monkeypatch):
    def fake_get(url, timeout=None, **kw):
        assert timeout == 10
        if "percona-server/" in url:
            return _resp(SAMPLE)
        raise requests.ConnectionError("down")

    monkeypatch.setattr(lifecycle.requests, "get", fake_get)
    prev = {"percona/pxb-docs": [VersionInfo("8.4", "latest", False)]}
    out = lifecycle.fetch_lifecycle(
        {"percona/psmysql-docs": "percona-server", "percona/pxb-docs": "percona-xtrabackup"},
        previous=prev)
    assert [v.version for v in out["percona/psmysql-docs"]] == ["9.7", "8.4", "8.0"]
    assert out["percona/pxb-docs"] == prev["percona/pxb-docs"]


def test_fetch_404_means_no_lifecycle(monkeypatch):
    monkeypatch.setattr(lifecycle.requests, "get", lambda *a, **k: _resp({}, 404))
    # Stored as an explicit empty entry: key presence means "known, none published".
    assert lifecycle.fetch_lifecycle({"percona/percona-toolkit": "percona-toolkit"}) == {
        "percona/percona-toolkit": []}


def test_save_load_roundtrip(tmp_path):
    data = {"percona/psmysql-docs": lifecycle.parse_versions_json(SAMPLE)}
    lifecycle.save_lifecycle(tmp_path / "lifecycle.json", data)
    back = lifecycle.load_lifecycle(tmp_path / "lifecycle.json")
    assert [(v.version, v.status) for v in back["percona/psmysql-docs"]] == [
        ("9.7", "latest"), ("8.4", "supported"), ("8.0", "eol")]
    assert lifecycle.load_lifecycle(tmp_path / "missing.json") == {}


def test_product_aliases():
    names = ["pxb", "percona/pxb-docs", "percona-xtrabackup", "pxb-docs", "PXB"]
    assert {lifecycle.resolve_product(n, URL_MAP) for n in names} == {"percona/pxb-docs"}
    assert lifecycle.resolve_product("percona-server", URL_MAP) == "percona/psmysql-docs"
    assert lifecycle.resolve_product("psmysql-docs", URL_MAP) == "percona/psmysql-docs"


def test_unknown_product_lists_known():
    assert lifecycle.resolve_product("nope", URL_MAP) is None
    out = lifecycle.describe_versions("nope", {}, {}, URL_MAP)
    assert out["error"] and "percona/pxb-docs" in out["known_products"]
    assert "percona/pxb-docs" in lifecycle.render_markdown(out)


def test_describe_and_render():
    life = {"percona/psmysql-docs": lifecycle.parse_versions_json(SAMPLE)}
    out = lifecycle.describe_versions(
        "percona-server", life, {"percona/psmysql-docs": ["8.0", "8.4"]}, URL_MAP)
    assert out["product"] == "percona/psmysql-docs"
    md = lifecycle.render_markdown(out)
    assert "| Version | Status | Indexed in DK |" in md
    assert "| 9.7 | latest | no |" in md
    assert "| 8.0 | eol | yes |" in md


def test_describe_without_lifecycle_reports_indexed_only():
    out = lifecycle.describe_versions(
        "pbm-docs", {}, {"percona/pbm-docs": ["2.17"]}, URL_MAP)
    assert out["versions"] == []
    md = lifecycle.render_markdown(out)
    assert "not available yet" in md and "2.17" in md


def test_published_empty_list_vs_unfetched():
    out = lifecycle.describe_versions(
        "pbm-docs", {"percona/pbm-docs": []}, {}, URL_MAP, present={"percona/pbm-docs"})
    md = lifecycle.render_markdown(out)
    assert "No version list is published" in md and "none recorded" not in md
    assert "unversioned" in md


def test_unversioned_repo_with_chunks_is_indexed():
    life = {"percona/pbm-docs": lifecycle.parse_versions_json(
        [{"version": "2.17.0", "title": "2.17", "aliases": ["latest"]},
         {"version": "2.16.0", "title": "2.16", "aliases": []}])}
    out = lifecycle.describe_versions(
        "pbm", life, {}, URL_MAP, present={"percona/pbm-docs"})
    md = lifecycle.render_markdown(out)
    assert "| 2.17.0 | latest | yes (current docs, unversioned) |" in md
    assert "| 2.16.0 | supported | no |" in md


def test_unversioned_default_version_row_is_marked():
    url_map = {"percona/pmm": ("percona-monitoring-and-management", "3")}
    life = {"percona/pmm": lifecycle.parse_versions_json(
        [{"version": "3", "title": "3.x (LATEST)"}, {"version": "2", "title": "2.x"}])}
    md = lifecycle.render_markdown(lifecycle.describe_versions(
        "pmm", life, {}, url_map, present={"percona/pmm"}))
    assert "| 3 | latest | yes (current docs, unversioned) |" in md
    assert "| 2 | supported | no |" in md


def test_empty_index_status_is_unknown():
    life = {"percona/psmysql-docs": lifecycle.parse_versions_json(SAMPLE)}
    md = lifecycle.render_markdown(lifecycle.describe_versions(
        "percona-server", life, {}, URL_MAP))
    assert "| 9.7 | latest | unknown |" in md and "| no |" not in md


PMM_MAP = {
    "percona/pmm-doc": ("percona-monitoring-and-management", "3"),
    "percona/pmm": ("percona-monitoring-and-management", "3"),
}


@pytest.mark.parametrize("name", ["pmm", "percona-monitoring-and-management",
                                  "percona/pmm", "pmm-doc"])
def test_pmm_prefers_current_repo(name):
    expected = "percona/pmm-doc" if name == "pmm-doc" else "percona/pmm"
    assert lifecycle.resolve_product(name, PMM_MAP) == expected


def test_shared_slug_prefers_repo_with_content_and_unions_versions():
    url_map = {"percona/a-doc": ("shared", None), "percona/a": ("shared", None)}
    assert lifecycle.resolve_product("shared", url_map, present={"percona/a-doc"}) == "percona/a-doc"
    life = {"percona/a": lifecycle.parse_versions_json([{"version": "1", "title": "1 (LATEST)"}])}
    out = lifecycle.describe_versions(
        "shared", life, {"percona/a-doc": ["1"]}, url_map, present={"percona/a-doc"})
    assert out["versions"][0]["indexed"] is True


# --- tool, REST route and remote shim over the fixture corpus ---------------

from fastapi.testclient import TestClient  # noqa: E402

from percona_dk import mcp_remote_shim, mcp_server, server  # noqa: E402
from test_agent_tools import call_tool, corpus  # noqa: E402,F401
from test_remote_shim import backend  # noqa: E402,F401


@pytest.fixture
def stored(corpus, monkeypatch):  # noqa: F811
    for mod in (mcp_server, server):
        monkeypatch.setattr(mod, "CHROMA_DIR", corpus / "chroma")
        monkeypatch.setattr(mod, "_indexed_repos_cache", None)
    monkeypatch.setattr(lifecycle.requests, "get",
                        lambda *a, **k: pytest.fail("no network expected"))
    lifecycle.save_lifecycle(
        corpus / "lifecycle.json",
        {"percona/pxb-docs": lifecycle.parse_versions_json(
            [{"version": "8.4", "title": "8.4 (LATEST)"},
             {"version": "8.0", "title": "8.0"},
             {"version": "2.4", "title": "2.4 (EOL)"}])})
    return corpus


def test_mcp_tool_table(stored):
    out = call_tool("list_versions", product="pxb")
    assert "| 8.4 | latest | yes |" in out
    assert "| 8.0 | supported | yes |" in out
    assert "| 2.4 | eol | no |" in out


def test_no_live_fetch_when_key_absent(stored, backend):  # noqa: F811
    # psmysql is not stored. No path may touch the network (the `stored`
    # fixture fails the test on any requests.get).
    from test_remote_shim import call
    assert "not available yet" in call_tool("list_versions", product="percona-server")
    assert "not available yet" in call(
        mcp_remote_shim.mcp, "list_versions", product="percona-server")
    assert TestClient(server.app).get("/versions/percona-server").status_code == 200


def test_rest_product_length_capped(stored):
    assert TestClient(server.app).get("/versions/" + "x" * 101).status_code == 422


def test_mcp_tool_unknown(stored):
    assert "Known products" in call_tool("list_versions", product="nope")


def test_rest_route(stored):
    c = TestClient(server.app)
    body = c.get("/versions/percona-xtrabackup").json()
    assert body["product"] == "percona/pxb-docs"
    assert {v["version"]: v["indexed"] for v in body["versions"]} == {
        "8.4": True, "8.0": True, "2.4": False}
    resp = c.get("/versions/nope")
    assert resp.status_code == 404 and "Known products" in resp.json()["detail"]


def test_shim_matches_native_tool(stored, backend):  # noqa: F811
    from test_remote_shim import call
    assert call(mcp_remote_shim.mcp, "list_versions", product="pxb") == call_tool(
        "list_versions", product="pxb")
    assert backend[-1][1] == "/versions/pxb"
