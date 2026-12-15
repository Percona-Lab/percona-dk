"""Search backends: percona-dk REST and any MCP search tool."""

from __future__ import annotations

import asyncio
import re

import requests

from percona_dk.eval.metrics import Hit

_URL_LINE = re.compile(r"\*\*URL:\*\* (\S+)")
_ANY_URL = re.compile(r"https?://[^\s)>\]\"'`]+")
_VERSION_LINE = re.compile(r"\*\*Version:\*\* (\S+)")
_SOURCE_LINE = re.compile(r"\*\*Source:\*\* (\S+)")


class RestBackend:
    def __init__(self, base_url: str, timeout: float = 60.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def search(self, query: str, version: str | None, top_k: int) -> list[Hit]:
        resp = requests.post(
            f"{self.base_url}/search",
            json={"query": query, "top_k": top_k, "version": version},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return [
            Hit(
                url=r["page_url"],
                version=r.get("version") or None,
                source_repo=r.get("source_repo", ""),
            )
            for r in resp.json().get("results", [])
        ]


def parse_mcp_text(text: str) -> list[Hit]:
    """Extract hits from `search_percona_docs` Markdown, or any text with URLs."""
    blocks = re.split(r"(?m)^### Result \d+", text)[1:]
    hits: list[Hit] = []
    for block in blocks:
        url = _URL_LINE.search(block)
        if not url:
            continue
        ver = _VERSION_LINE.search(block)
        src = _SOURCE_LINE.search(block)
        hits.append(
            Hit(
                url=url.group(1),
                version=ver.group(1) if ver else None,
                source_repo=src.group(1) if src else "",
            )
        )
    if hits:
        return hits
    urls = [u.rstrip(".,;:") for u in _ANY_URL.findall(text)]
    return [Hit(url=u, version=None, source_repo="") for u in urls]


class McpBackend:
    def __init__(
        self,
        url: str,
        tool: str = "search_percona_docs",
        query_arg: str = "query",
        headers: dict | None = None,
    ):
        self.url = url
        self.tool = tool
        self.query_arg = query_arg
        self.headers = headers or {}
        self._accepts: set[str] | None = None

    def search(self, query: str, version: str | None, top_k: int) -> list[Hit]:
        return asyncio.run(self._search(query, version, top_k))

    async def _search(self, query: str, version: str | None, top_k: int) -> list[Hit]:
        from fastmcp import Client
        from fastmcp.client.transports import StreamableHttpTransport

        transport = StreamableHttpTransport(self.url, headers=self.headers or None)
        async with Client(transport) as client:
            if self._accepts is None:
                tools = await client.list_tools()
                schema = next(
                    (t.inputSchema for t in tools if t.name == self.tool), None
                )
                self._accepts = set((schema or {}).get("properties", {}))
            args: dict = {self.query_arg: query}
            if "top_k" in self._accepts:
                args["top_k"] = top_k
            if version and "version" in self._accepts:
                args["version"] = version
            result = await client.call_tool(self.tool, args)
        text = "\n".join(
            getattr(c, "text", "") for c in getattr(result, "content", []) or []
        )
        return parse_mcp_text(text)
