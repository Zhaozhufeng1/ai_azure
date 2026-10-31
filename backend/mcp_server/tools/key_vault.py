"""`key_vault` MCP tool — retrieves secrets from Azure Key Vault.

Two layers of access control:

  - Per caller (this module): KEY_VAULT_SECRET_POLICY maps each secret name to
    the Entra group object IDs allowed to read it, e.g.
    {"hr-api-key": ["<hr-admins-group-oid>"], "public-banner": []}.
    Secrets not in the map are denied (and hidden from list_secrets); an empty
    list allows any authenticated user. Groups come from the caller's verified
    token, never from the request body. The default policy ({}) denies all.
  - Per service (Azure RBAC): APIM's managed identity must be able to read the
    secret ("Key Vault Secrets User").

Without the per-caller check, any valid MCP token could read every secret that
APIM's identity can read.

All requests are routed through APIM for centralized governance, logging,
and managed identity authentication. APIM proxies the request to the Key Vault
private endpoint and injects the managed identity token.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import httpx
from igm_shared.config import get_settings
from igm_shared.telemetry import security_event

SCHEMA: dict[str, Any] = {
    "name": "key_vault",
    "description": "Retrieve secrets from Azure Key Vault (access-controlled per user group).",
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


class SecretPolicyError(Exception):
    """KEY_VAULT_SECRET_POLICY is not a valid JSON object."""


def _load_policy() -> dict[str, list[str]]:
    try:
        policy = json.loads(get_settings().key_vault_secret_policy or "{}")
    except json.JSONDecodeError as exc:
        raise SecretPolicyError(f"Invalid KEY_VAULT_SECRET_POLICY: {exc}") from exc
    if not isinstance(policy, dict):
        raise SecretPolicyError("Invalid KEY_VAULT_SECRET_POLICY: expected a JSON object")
    return policy


def _allowed(policy: dict[str, list[str]], secret_name: str, caller_groups: list[str]) -> bool:
    if secret_name not in policy:
        return False
    allowed_groups = policy[secret_name] or []
    return not allowed_groups or bool(set(allowed_groups) & set(caller_groups))


async def run(
    arguments: dict[str, Any],
    caller_oid: str = "",
    caller_groups: list[str] | None = None,
) -> dict[str, Any]:
    s = get_settings()
    action = arguments.get("action", "")
    groups = caller_groups or []

    try:
        policy = _load_policy()
    except SecretPolicyError as exc:
        # Fail closed: a broken policy must not fall back to "allow".
        return {"error": str(exc)}

    headers = {
        "Content-Type": "application/json",
        "Ocp-Apim-Subscription-Key": s.apim_subscription_key,
    }

    if action == "list_secrets":
        async with httpx.AsyncClient(timeout=30) as client:
            url = f"{s.apim_base_url}/secrets?api-version=7.4"
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        visible = []
        for item in data.get("value", []):
            name = item["id"].split("/")[-1]
            # Only secrets this caller may read are listed at all.
            if _allowed(policy, name, groups):
                visible.append(
                    {"name": name, "enabled": item.get("attributes", {}).get("enabled", False)}
                )
        return {"secrets": visible}

    if action == "get_secret":
        secret_name = arguments.get("secret_name", "")
        if not secret_name:
            return {"error": "secret_name is required for get_secret action"}
        if not _allowed(policy, secret_name, groups):
            security_event(
                "secret_access_denied",
                f"Caller may not read secret '{secret_name}'",
                caller_oid=caller_oid,
                secret_name=secret_name,
            )
            # Same answer as a missing secret: do not reveal which names exist.
            return {"error": f"Secret '{secret_name}' not found or not accessible."}
        async with httpx.AsyncClient(timeout=30) as client:
            url = f"{s.apim_base_url}/secrets/{quote(secret_name, safe='')}?api-version=7.4"
            resp = await client.get(url, headers=headers)
        if resp.status_code == 404:
            return {"error": f"Secret '{secret_name}' not found or not accessible."}
        resp.raise_for_status()
        data = resp.json()
        return {
            "secret_name": secret_name,
            "value": data.get("value", ""),
            "note": "Access-controlled by KEY_VAULT_SECRET_POLICY and Azure RBAC.",
        }

    return {"error": f"Unknown action: {action}"}
