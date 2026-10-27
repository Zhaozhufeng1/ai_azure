"""`ai_search` MCP tool — queries Azure AI Search with ACL security trimming.

The caller's Entra group object IDs are combined into an OData filter against
the document `group_ids` field so that only authorized documents are returned.

Uses managed identity (DefaultAzureCredential) for authentication when running
in Azure, with API key fallback for local development.
"""

from __future__ import annotations

from typing import Any

import httpx
from azure.core.credentials import AccessToken
from azure.identity import DefaultAzureCredential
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

# Cache the credential for reuse
_credential: DefaultAzureCredential | None = None


def _get_credential() -> DefaultAzureCredential:
    global _credential
    if _credential is None:
        _credential = DefaultAzureCredential()
    return _credential


async def _get_search_token() -> str | None:
    """Get a bearer token for Azure AI Search using managed identity."""
    try:
        credential = _get_credential()
        token: AccessToken = credential.get_token("https://search.azure.com/.default")
        return token.token
    except Exception:
        return None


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

    url = f"{s.search_endpoint}/indexes/{s.search_index}/docs/search?api-version=2024-07-01"
    body: dict[str, Any] = {
        "search": query,
        "top": top,
        "queryType": "simple",
        "select": "id,title,content,group_ids",
    }
    filt = _acl_filter(caller_groups)
    if filt:
        body["filter"] = filt

    headers = {"Content-Type": "application/json"}

    # Try managed identity first, fall back to API key
    token = await _get_search_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    elif s.search_api_key:
        headers["api-key"] = s.search_api_key
    else:
        return {"error": "No authentication method available for AI Search"}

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
