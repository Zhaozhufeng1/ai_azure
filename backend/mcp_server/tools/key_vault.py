"""`key_vault` MCP tool — retrieves secrets from Azure Key Vault.

Access is controlled by Key Vault RBAC — the MCP server's managed identity
must have the "Key Vault Secrets User" role on the target secrets.

All requests are routed through APIM for centralized governance, logging,
and managed identity authentication. APIM proxies the request to the Key Vault
private endpoint and injects the managed identity token.
"""

from __future__ import annotations

from typing import Any

import httpx
from igm_shared.config import get_settings

SCHEMA: dict[str, Any] = {
    "name": "key_vault",
    "description": "Retrieve secrets from Azure Key Vault (access-controlled by RBAC).",
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["get_secret", "list_secrets"],
                "description": "Action to perform.",
            },
            "secret_name": {
                "type": "string",
                "description": "Name of the secret to retrieve (required for get_secret).",
            },
        },
        "required": ["action"],
    },
}


async def run(arguments: dict[str, Any], caller_oid: str = "") -> dict[str, Any]:
    s = get_settings()
    action = arguments.get("action", "")

    headers = {
        "Content-Type": "application/json",
        "Ocp-Apim-Subscription-Key": s.apim_subscription_key,
    }

    async with httpx.AsyncClient(timeout=30) as client:
        if action == "list_secrets":
            url = f"{s.apim_base_url}/secrets?api-version=7.4"
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            return {
                "secrets": [
                    {
                        "name": s["id"].split("/")[-1],
                        "enabled": s.get("attributes", {}).get("enabled", False),
                    }
                    for s in data.get("value", [])
                ],
            }

        if action == "get_secret":
            secret_name = arguments.get("secret_name", "")
            if not secret_name:
                return {"error": "secret_name is required for get_secret action"}
            url = f"{s.apim_base_url}/secrets/{secret_name}?api-version=7.4"
            resp = await client.get(url, headers=headers)
            if resp.status_code == 404:
                return {
                    "error": f"Secret '{secret_name}' not found or not accessible. "
                    "Ensure the MCP server's managed identity has 'Key Vault Secrets User' role."
                }
            resp.raise_for_status()
            data = resp.json()
            return {
                "secret_name": secret_name,
                "value": data.get("value", ""),
                "note": "This secret is access-controlled by Azure RBAC.",
            }

    return {"error": f"Unknown action: {action}"}
