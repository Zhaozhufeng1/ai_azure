"""`ai_search` MCP tool — queries Azure AI Search with ACL security trimming.

The caller's Entra group object IDs are combined into an OData filter against
the document `group_ids` field so that only authorized documents are returned.

All requests are routed through APIM for centralized governance, logging,
and managed identity authentication. APIM proxies the request to the AI Search
private endpoint and injects the managed identity token.
"""

from __future__ import annotations

from typing import Any

import httpx
from igm_shared.config import get_settings

SCHEMA: dict[str, Any] = {
    "name": "ai_search",
    "description": "Search the HR knowledge base (access-controlled).",
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query."},
            "top": {"type": "integer", "default": 5},
        },
        "required": ["query"],
    },
}


def _acl_filter(group_ids: list[str]) -> str | None:
    if not group_ids:
        # No groups → only documents explicitly marked public.
        return "group_ids/any(g: g eq 'public')"
    quoted = ",".join(f"'{g}'" for g in [*group_ids, "public"])
    return f"group_ids/any(g: search.in(g, '{quoted}'))"


async def run(arguments: dict[str, Any], caller_groups: list[str]) -> dict[str, Any]:
    s = get_settings()
    query = arguments["query"]
    top = int(arguments.get("top", 5))

    # Route through APIM for centralized governance
    url = (
        f"{s.apim_base_url}/search/indexes/{s.search_index}/docs/search"
        f"?api-version=2024-07-01"
    )
    body: dict[str, Any] = {
        "search": query,
        "top": top,
        "queryType": "simple",
        "select": "id,title,content,group_ids",
    }
    filt = _acl_filter(caller_groups)
    if filt:
        body["filter"] = filt

    headers = {
        "Content-Type": "application/json",
        "Ocp-Apim-Subscription-Key": s.apim_subscription_key,
    }

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(url, json=body, headers=headers)
        resp.raise_for_status()
        data = resp.json()

    results = [
        {
            "id": d.get("id"),
            "title": d.get("title"),
            "content": d.get("content"),
            "score": d.get("@search.score"),
        }
        for d in data.get("value", [])
    ]
    return {"results": results}
