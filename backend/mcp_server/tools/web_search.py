"""`web_search` MCP tool — calls an external web search provider (e.g. Bing)."""

from __future__ import annotations

from typing import Any

import httpx
from igm_shared.config import get_settings

SCHEMA: dict[str, Any] = {
    "name": "web_search",
    "description": "Search the public web for up-to-date information.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query."},
            "count": {"type": "integer", "default": 5},
        },
        "required": ["query"],
    },
}


async def run(arguments: dict[str, Any]) -> dict[str, Any]:
    s = get_settings()
    query = arguments["query"]
    count = int(arguments.get("count", 5))

    headers = {"Ocp-Apim-Subscription-Key": s.web_search_api_key}
    params = {"q": query, "count": count, "responseFilter": "Webpages"}

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(s.web_search_endpoint, headers=headers, params=params)
        resp.raise_for_status()
        data = resp.json()

    pages = data.get("webPages", {}).get("value", [])
    results = [
        {"name": p.get("name"), "url": p.get("url"), "snippet": p.get("snippet")} for p in pages
    ]
    return {"results": results}
