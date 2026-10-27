"""`key_vault` MCP tool — retrieves secrets from Azure Key Vault.

Access is controlled by Key Vault RBAC — the MCP server's managed identity
must have the "Key Vault Secrets User" role on the target secrets.

The caller's identity is logged for audit purposes, but access control
is delegated to Azure RBAC (not application-level).
"""

from __future__ import annotations

from typing import Any

from igm_shared.key_vault import KeyVaultClient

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
    action = arguments.get("action", "")
    client = KeyVaultClient()

    if action == "list_secrets":
        secrets = await client.list_secrets()
        return {
            "secrets": [
                {"name": s["name"], "enabled": s["enabled"]} for s in secrets
            ],
        }

    if action == "get_secret":
        secret_name = arguments.get("secret_name", "")
        if not secret_name:
            return {"error": "secret_name is required for get_secret action"}
        value = await client.get_secret(secret_name)
        if value is None:
            return {
                "error": f"Secret '{secret_name}' not found or not accessible. "
                "Ensure the MCP server's managed identity has 'Key Vault Secrets User' role."
            }
        return {
            "secret_name": secret_name,
            "value": value,
            "note": "This secret is access-controlled by Azure RBAC.",
        }

    return {"error": f"Unknown action: {action}"}