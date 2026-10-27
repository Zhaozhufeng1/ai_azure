"""OBO (On-Behalf-Of) token exchange client.

Exchanges a user's access token for a token targeting a downstream service,
using the Entra ID OBO flow with a managed identity or client credentials.
"""

from __future__ import annotations

from typing import Any

import httpx

from .config import get_settings


async def exchange_token(
    user_token: str,
    target_scope: str,
) -> str | None:
    """Exchange a user token for a token targeting the given scope.

    In Azure, this uses the managed identity's client_id to perform the OBO
    exchange. In local dev, it falls back to passing the original token.
    """
    s = get_settings()

    if not s.tenant_id or not s.client_id:
        # Local dev mode: no OBO possible, return None (caller uses original token)
        return None

    url = f"https://login.microsoftonline.com/{s.tenant_id}/oauth2/v2.0/token"

    # Use client credentials (managed identity or service principal) for OBO.
    # In ACA with managed identity, we use the identity's client_id.
    # For local dev with a service principal, use client_secret.
    data: dict[str, Any] = {
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "client_id": s.client_id,
        "requested_token_use": "on_behalf_of",
        "assertion": user_token,
        "scope": target_scope,
    }

    # If we have a client secret (local dev), use it.
    client_secret = s.client_secret if hasattr(s, "client_secret") else ""
    if client_secret:
        data["client_secret"] = client_secret
    else:
        # In Azure, managed identity handles the client assertion automatically.
        # For ACA, we need to use the MSI endpoint to get a client assertion.
        # This is a simplified version - in production, use azure-identity's
        # OnBehalfOfCredential.
        pass

    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(url, data=data)
        if resp.status_code != 200:
            return None
        result = resp.json()
        return result.get("access_token")


def get_obo_scope_for_agent(agent_name: str) -> str:
    """Get the OBO scope for a target agent.

    The scope format is: api://<app-id>/<app-role>
    """
    s = get_settings()
    uri_map = {
        "supervisor": s.supervisor_app_id_uri,
        "research": s.research_app_id_uri,
        "hr": s.hr_app_id_uri,
        "mcp": s.mcp_app_id_uri,
    }
    role_map = {
        "supervisor": s.supervisor_app_role,
        "research": s.research_app_role,
        "hr": s.hr_app_role,
        "mcp": "",  # MCP uses the default scope, not an app role
    }

    base_uri = uri_map.get(agent_name, "")
    role = role_map.get(agent_name, "")

    if role:
        return f"{base_uri}/.{role}"
    return f"{base_uri}/.default"
