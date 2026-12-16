# Changelog

All notable changes to percona-dk. Versions follow [Semantic Versioning](https://semver.org/); the MCP tool interface is the public API.

## [1.0.0]

First stable release. Freezes the v1 MCP tool interface.

### Tool interface v1

| Tool | Parameters (required in bold) |
|---|---|
| `search_percona_docs` | **`query`**, `top_k`, `version`, `source` (`auto`, `docs`, `community`, `all`) |
| `get_percona_doc` | `url`, or `repo` + `path` (+ `version`); `max_chars`, `offset` |
| `list_versions` | **`product`** |
| `give_feedback` | **`message`**, **`category`** (`documentation`, `product`, `mcp_server`, `other`), `context`, `severity`, `tool_name` |

Within v1, changes are additive only: new tools, new optional parameters, new enum values and new alternatives for a parameter's type. No tool or parameter is removed or renamed, no parameter becomes required, and no accepted value stops being accepted. Tool descriptions may be reworded. A changed default is allowed, but it changes behaviour, so it is listed here. `tests/contract/tools_v1.json` holds the snapshot, and `tests/test_contract.py` enforces it.

### Added

- `server.json`, the MCP registry server card for the hosted endpoint `https://docs-mcp.percona.com/mcp`.
- Install snippets for the hosted endpoint in the README: Claude Code, Claude Desktop, Cursor and VS Code.
- The MCP server reports the package version in its `serverInfo`.

### Changed

- The version is defined once, in `percona_dk/__init__.py`.

## [0.2.0]

Earlier releases: see the GitHub release notes.
