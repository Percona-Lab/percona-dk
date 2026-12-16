"""The v1 tool contract: names and input schemas of the MCP tools.

tests/contract/tools_v1.json is a snapshot of the v1 interface, sorted by
tool name, without descriptions (wording can improve without a contract
change). Within v1, changes must be additive: no tool or parameter may be
removed or renamed, no parameter may become required, and no type may
change. Allowed: new tools, new optional parameters, new enum values,
reordered or added anyOf branches, and changed defaults (defaults are
behaviour, so note the change in CHANGELOG.md).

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
# Keys that describe a schema without constraining it. They are stripped
# from schema nodes only, never from a map of names such as `properties`,
# so a parameter called `title` or `description` stays.
_DOC_KEYS = {"description", "title", "examples"}
_NAME_MAPS = {"properties", "$defs", "definitions", "patternProperties"}
_UNIONS = {"anyOf", "oneOf"}
_HOW_TO_UPDATE = (
    "If this change is intended and additive, regenerate the snapshot with "
    "`DK_UPDATE_CONTRACT=1 pytest tests/test_contract.py` and add a "
    "CHANGELOG.md entry. Removing or renaming a tool or parameter, making a "
    "parameter required or changing a type needs a v2 interface instead."
)


def _strip_docs(node):
    if isinstance(node, list):
        return [_strip_docs(v) for v in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for key, value in node.items():
        if key in _DOC_KEYS:
            continue
        if key in _NAME_MAPS and isinstance(value, dict):
            out[key] = {name: _strip_docs(sub) for name, sub in value.items()}
        else:
            out[key] = _strip_docs(value)
    return out


def normalize_schema(schema: dict) -> dict:
    """A tool's inputSchema without docs or serializer-specific keys.

    fastmcp 3 adds a top-level `"additionalProperties": false` and fastmcp 2
    doesn't; it changes nothing for a caller sending valid arguments.
    """
    out = _strip_docs(copy.deepcopy(schema))
    if out.get("additionalProperties") is False:
        del out["additionalProperties"]
    return out


def current_tools() -> list[dict]:
    async def _list():
        async with Client(mcp_server.mcp) as c:
            return await c.list_tools()
    tools = asyncio.run(_list())
    return sorted(
        ({"name": t.name, "inputSchema": normalize_schema(t.inputSchema)} for t in tools),
        key=lambda t: t["name"],
    )


def _load() -> list[dict]:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def _compatible(old, new) -> bool:
    """True if every value `old` accepts, `new` accepts too.

    Conservative: the shape must stay the same, except that defaults may
    change, enums may gain values, anyOf/oneOf branches may be reordered or
    added (a plain schema may become a union that includes it), and maps of
    names (properties, $defs) may gain entries. Any other added or changed
    keyword counts as a change, even one that only loosens.
    """
    if isinstance(old, dict) and isinstance(new, dict):
        new_keys = new.keys() - {"default"}
        union = next(iter(new_keys & _UNIONS), None)
        if union and new_keys == {union} and not old.keys() & _UNIONS:
            return any(_compatible(old, branch) for branch in new[union])
        if old.keys() - {"default"} != new_keys:
            return False
        for key, value in old.items():
            if key == "default":
                continue
            if key == "enum":
                if not set(value) <= set(new[key]):
                    return False
            elif key in _UNIONS:
                if not all(any(_compatible(o, n) for n in new[key]) for o in value):
                    return False
            elif key in _NAME_MAPS and isinstance(value, dict):
                if not _compatible_names(value, new[key]):
                    return False
            elif not _compatible(value, new[key]):
                return False
        return True
    if isinstance(old, list) and isinstance(new, list):
        return len(old) == len(new) and all(map(_compatible, old, new))
    return old == new


def _compatible_names(old: dict, new) -> bool:
    """A map of names keeps every old entry, compatibly; new names are fine."""
    return isinstance(new, dict) and all(
        name in new and _compatible(schema, new[name]) for name, schema in old.items())


def _by_name(tools: list[dict]) -> dict[str, dict]:
    return {t["name"]: t["inputSchema"] for t in tools}


def _without(schema: dict, *keys: str) -> dict:
    return {k: v for k, v in schema.items() if k not in keys}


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
            elif not _compatible(old_prop, new_props[param]):
                problems.append(f"{name}: parameter {param!r} changed type: "
                                f"{old_prop} -> {new_props[param]}")
        newly_required = set(new_schema.get("required", [])) - set(old_schema.get("required", []))
        for param in sorted(newly_required):
            problems.append(f"{name}: parameter {param!r} is now required")
        # Everything else: $defs (which $ref'd parameters point at), the
        # top-level type and any other top-level keyword.
        old_rest = _without(old_schema, "properties", "required")
        new_rest = _without(new_schema, "properties", "required")
        for defs in ("$defs", "definitions"):  # a new parameter may add the first defs
            if defs in new_rest and defs not in old_rest:
                old_rest[defs] = {}
        if not _compatible(old_rest, new_rest):
            problems.append(f"{name}: schema changed outside its parameters")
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


# Review follow-ups: checker coverage and serializer differences.

def test_normalize_keeps_parameters_named_like_doc_keys():
    schema = {"type": "object", "description": "d", "properties": {
        "title": {"type": "string", "title": "Title"},
        "description": {"type": "string", "description": "x"}}}
    assert normalize_schema(schema) == {"type": "object", "properties": {
        "title": {"type": "string"}, "description": {"type": "string"}}}


def test_normalize_drops_top_level_additional_properties():
    # fastmcp 3 emits it, fastmcp 2 doesn't; callers can't tell the difference.
    assert normalize_schema({"type": "object", "additionalProperties": False,
                             "properties": {}}) == {"type": "object", "properties": {}}


def test_checker_flags_changed_defs():
    def schema(t):
        return [{"name": "t", "inputSchema": {
            "type": "object", "properties": {"p": {"$ref": "#/$defs/P"}},
            "$defs": {"P": {"type": t}}}}]
    assert additive_violations(schema("string"), schema("string")) == []
    assert additive_violations(schema("string"), schema("integer")) != []


def test_checker_flags_top_level_changes():
    old = _tool({"q": {"type": "string"}})
    new = copy.deepcopy(old)
    new[0]["inputSchema"]["minProperties"] = 1
    assert additive_violations(old, new) != []


def test_checker_allows_reordered_and_added_union_branches():
    old = _tool({"v": {"anyOf": [{"type": "string"}, {"type": "null"}]}})
    reordered = _tool({"v": {"anyOf": [{"type": "null"}, {"type": "string"}]}})
    widened = _tool({"v": {"anyOf": [{"type": "string"}, {"type": "null"},
                                     {"type": "integer"}]}})
    assert additive_violations(old, reordered) == []
    assert additive_violations(old, widened) == []
    assert additive_violations(widened, old) != []


def test_checker_allows_new_parameter_with_defs():
    old = [{"name": "t", "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}}}]
    new = [{"name": "t", "inputSchema": {
        "type": "object",
        "properties": {"q": {"type": "string"}, "m": {"$ref": "#/$defs/M", "default": "a"}},
        "$defs": {"M": {"enum": ["a"], "type": "string"}}}}]
    assert additive_violations(old, new) == []
    newer = copy.deepcopy(new)
    newer[0]["inputSchema"]["$defs"]["N"] = {"type": "integer"}
    assert additive_violations(new, newer) == []
    del newer[0]["inputSchema"]["$defs"]["M"]
    assert additive_violations(new, newer) != []


def test_checker_allows_widening_a_scalar_to_a_union():
    old = _tool({"s": {"type": "string"}})
    assert additive_violations(old, _tool({"s": {"anyOf": [{"type": "string"},
                                                           {"type": "null"}],
                                                 "default": None}})) == []
    assert additive_violations(old, _tool({"s": {"anyOf": [{"type": "integer"},
                                                           {"type": "null"}]}})) != []


def test_checker_nested_object_fields():
    def obj(props):
        return _tool({"o": {"type": "object", "properties": props}})
    a = {"type": "string"}
    assert additive_violations(obj({"a": a}), obj({"a": a, "b": a})) == []
    assert additive_violations(obj({"a": a, "default": a}), obj({"a": a})) != []
