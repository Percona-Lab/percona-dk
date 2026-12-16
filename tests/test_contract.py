"""The v1 tool contract: names and input schemas of the MCP tools.

tests/contract/tools_v1.json is a snapshot of the v1 interface, sorted by
tool name, without descriptions (wording can improve without a contract
change). Within v1, changes must be additive: no tool or parameter may be
removed or renamed, no parameter may become required, and no type may
change.

After an additive change (a new optional parameter or a new tool), update
the snapshot on purpose and say so in CHANGELOG.md:

    DK_UPDATE_CONTRACT=1 pytest tests/test_contract.py
"""

import asyncio
import copy
import json
import os
from pathlib import Path

from fastmcp import Client

from percona_dk import mcp_server

SNAPSHOT = Path(__file__).parent / "contract" / "tools_v1.json"
V1_TOOLS = {"search_percona_docs", "get_percona_doc", "list_versions", "give_feedback"}
# Keys that describe a schema without constraining it.
_DOC_KEYS = {"description", "title", "examples"}
_HOW_TO_UPDATE = (
    "If this change is intended and additive, regenerate the snapshot with "
    "`DK_UPDATE_CONTRACT=1 pytest tests/test_contract.py` and add a "
    "CHANGELOG.md entry. Removing or renaming a tool or parameter, making a "
    "parameter required or changing a type needs a v2 interface instead."
)


def _strip_docs(node):
    if isinstance(node, dict):
        return {k: _strip_docs(v) for k, v in node.items() if k not in _DOC_KEYS}
    if isinstance(node, list):
        return [_strip_docs(v) for v in node]
    return node


def current_tools() -> list[dict]:
    async def _list():
        async with Client(mcp_server.mcp) as c:
            return await c.list_tools()
    tools = asyncio.run(_list())
    return sorted(
        ({"name": t.name, "inputSchema": _strip_docs(copy.deepcopy(t.inputSchema))}
         for t in tools),
        key=lambda t: t["name"],
    )


def _load() -> list[dict]:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def _compatible(old, new) -> bool:
    """True if every value `old` accepts, `new` accepts too (same shape;
    enums may gain values)."""
    if isinstance(old, dict) and isinstance(new, dict):
        if old.keys() != new.keys():
            return False
        for key, value in old.items():
            if key == "enum":
                if not set(value) <= set(new[key]):
                    return False
            elif not _compatible(value, new[key]):
                return False
        return True
    if isinstance(old, list) and isinstance(new, list):
        return len(old) == len(new) and all(map(_compatible, old, new))
    return old == new


def _by_name(tools: list[dict]) -> dict[str, dict]:
    return {t["name"]: t["inputSchema"] for t in tools}


def additive_violations(old: list[dict], new: list[dict]) -> list[str]:
    """Breaking differences between two tool lists ([] if `new` only adds)."""
    problems = []
    new_by_name = _by_name(new)
    for name, old_schema in _by_name(old).items():
        new_schema = new_by_name.get(name)
        if new_schema is None:
            problems.append(f"tool {name!r} was removed")
            continue
        old_props = old_schema.get("properties", {})
        new_props = new_schema.get("properties", {})
        for param, old_prop in old_props.items():
            if param not in new_props:
                problems.append(f"{name}: parameter {param!r} was removed")
                continue
            old_type = {k: v for k, v in old_prop.items() if k != "default"}
            new_type = {k: v for k, v in new_props[param].items() if k != "default"}
            if not _compatible(old_type, new_type):
                problems.append(f"{name}: parameter {param!r} changed type: "
                                f"{old_type} -> {new_type}")
        newly_required = set(new_schema.get("required", [])) - set(old_schema.get("required", []))
        for param in sorted(newly_required):
            problems.append(f"{name}: parameter {param!r} is now required")
    return problems


def test_snapshot_lists_the_v1_tools():
    assert {t["name"] for t in _load()} == V1_TOOLS
    assert [t["name"] for t in _load()] == sorted(V1_TOOLS)


def test_tools_match_v1_snapshot():
    tools = current_tools()
    if os.environ.get("DK_UPDATE_CONTRACT"):
        assert not additive_violations(_load(), tools), "refusing a breaking update"
        SNAPSHOT.write_text(json.dumps(tools, indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")
    assert tools == _load(), "The MCP tool schemas differ from the v1 snapshot. " + _HOW_TO_UPDATE


def test_v1_changes_are_additive():
    problems = additive_violations(_load(), current_tools())
    assert not problems, "Breaking change to the v1 tools:\n- " + "\n- ".join(problems) \
        + "\n" + _HOW_TO_UPDATE


# The checker itself, on hand-made schemas.

def _tool(props: dict, required=()) -> list[dict]:
    return [{"name": "t", "inputSchema": {"type": "object", "properties": props,
                                          "required": list(required)}}]


def test_checker_allows_new_optional_parameter_and_tool():
    old = _tool({"q": {"type": "string"}}, ["q"])
    new = _tool({"q": {"type": "string"}, "k": {"type": "integer", "default": 5}}, ["q"])
    new.append({"name": "u", "inputSchema": {"type": "object", "properties": {}}})
    assert additive_violations(old, new) == []


def test_checker_allows_new_enum_value():
    old = _tool({"s": {"anyOf": [{"enum": ["a", "b"], "type": "string"}, {"type": "null"}]}})
    new = _tool({"s": {"anyOf": [{"enum": ["a", "b", "c"], "type": "string"}, {"type": "null"}]}})
    assert additive_violations(old, new) == []
    assert additive_violations(new, old)[0].startswith("t: parameter 's' changed type")


def test_checker_allows_changed_default():
    old = _tool({"k": {"type": "integer", "default": 5}})
    assert additive_violations(old, _tool({"k": {"type": "integer", "default": 10}})) == []


def test_checker_flags_breaking_changes():
    old = _tool({"q": {"type": "string"}, "k": {"type": "integer", "default": 5}}, ["q"])
    assert additive_violations(old, []) == ["tool 't' was removed"]
    assert additive_violations(old, _tool({"query": {"type": "string"},
                                           "k": {"type": "integer", "default": 5}},
                                          ["query"])) == [
        "t: parameter 'q' was removed", "t: parameter 'query' is now required"]
    assert additive_violations(old, _tool({"q": {"type": "string"}, "k": {"type": "string"}},
                                          ["q"]))[0].startswith("t: parameter 'k' changed type")
    assert additive_violations(old, _tool({"q": {"type": "string"}, "k": {"type": "integer"}},
                                          ["q", "k"])) == ["t: parameter 'k' is now required"]


# One version everywhere: the package, both servers, the server card and
# the changelog.

ROOT = Path(__file__).resolve().parent.parent


def test_version_is_single_sourced():
    import re
    import tomllib

    import percona_dk
    from percona_dk import server, version_check

    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert "version" in project.get("dynamic", []) and "version" not in project
    v = percona_dk.__version__
    assert re.fullmatch(r"\d+\.\d+\.\d+", v)
    assert mcp_server.mcp.version == v
    assert server.app.version == v
    assert version_check.LOCAL_VERSION == v


def test_server_card_matches_package():
    import percona_dk

    card = json.loads((ROOT / "server.json").read_text())
    assert card["version"] == percona_dk.__version__
    assert card["name"] == "io.github.percona-lab/percona-dk"
    assert len(card["description"]) <= 100
    assert card["remotes"] == [{"type": "streamable-http",
                                "url": "https://docs-mcp.percona.com/mcp"}]


def test_changelog_starts_with_current_version():
    import percona_dk

    headings = [ln for ln in (ROOT / "CHANGELOG.md").read_text().splitlines()
                if ln.startswith("## ")]
    assert headings and headings[0].startswith(f"## [{percona_dk.__version__}]")
