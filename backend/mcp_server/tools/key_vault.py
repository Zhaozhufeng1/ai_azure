"""`key_vault` MCP tool — retrieves secrets from Azure Key Vault.

Two layers of access control:

  - Per caller (this module): KEY_VAULT_SECRET_POLICY maps each secret name to
    the Entra group object IDs allowed to read it, e.g.
    {"hr-api-key": ["<hr-admins-group-oid>"], "public-banner": []}.
    Secrets not in the map are denied (and hidden from list_secrets); an empty
    list allows any authenticated user. Groups come from the caller's verified
    token, never from the request body. The default policy ({}) denies all.
  - Per service (Azure RBAC): the MCP managed identity holds "Key Vault Secrets
    User" on each secret named in the policy, and nothing else in the vault
    (Terraform, identity module). So the tool cannot read an unlisted secret
    even if this check had a bug, and list_secrets never lists the vault: it
    reports the policy's secrets the caller may read.

Calls Key Vault through APIM /keyvault (KEY_VAULT_URL, set by Terraform to the
facade) with the MCP managed identity's token (no key).
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import httpx
from stss_shared import azure_auth
from stss_shared.config import get_settings
from stss_shared.telemetry import security_event

VAULT_SCOPE = "https://vault.azure.net/.default"
API_VERSION = "7.4"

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


def _secret_url(vault: str, name: str) -> str:
    return f"{vault}/secrets/{quote(name, safe='')}?api-version={API_VERSION}"


async def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {await azure_auth.azure_token(VAULT_SCOPE)}"}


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

    if action not in ("list_secrets", "get_secret"):
        return {"error": f"Unknown action: {action}"}
    if not s.key_vault_url:
        return {"error": "KEY_VAULT_URL not configured"}
    vault = s.key_vault_url.rstrip("/")

    if action == "list_secrets":
        # The identity may read only the policy's secrets, so list those (the
        # ones this caller may read) instead of the vault.
        readable = sorted(name for name in policy if _allowed(policy, name, groups))
        if not readable:
            return {"secrets": []}
        headers = await _headers()
        visible = []
        async with httpx.AsyncClient(timeout=30) as client:
            for name in readable:
                resp = await client.get(_secret_url(vault, name), headers=headers)
                if resp.status_code != 200:
                    continue  # missing or not granted: not listed
                attributes = resp.json().get("attributes", {})
                visible.append({"name": name, "enabled": attributes.get("enabled", False)})
        return {"secrets": visible}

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
        resp = await client.get(_secret_url(vault, secret_name), headers=await _headers())
    if resp.status_code in (403, 404):
        return {"error": f"Secret '{secret_name}' not found or not accessible."}
    resp.raise_for_status()
    data = resp.json()
    return {
        "secret_name": secret_name,
        "value": data.get("value", ""),
        "note": "Access-controlled by KEY_VAULT_SECRET_POLICY and Azure RBAC.",
    }
