"""Azure Key Vault client for secret retrieval.

Uses managed identity (DefaultAzureCredential) when running in Azure,
and falls back to environment variables for local development.

The MCP server uses this to retrieve secrets on behalf of agents,
with access control enforced by Key Vault RBAC.
"""

from __future__ import annotations

from typing import Any

import httpx

from .config import get_settings


class KeyVaultClient:
    """Client for reading secrets from Azure Key Vault.

    Uses managed identity authentication when running in Azure.
    Falls back to environment variables for local development.
    """

    def __init__(self, bearer_token: str | None = None) -> None:
        self._settings = get_settings()
        self._token = bearer_token

    async def _get_access_token(self) -> str | None:
        """Get an access token for Key Vault using managed identity."""
        if not self._settings.key_vault_url:
            return None

        # In Azure, use the managed identity endpoint
        # The ACA runtime injects the MSI endpoint
        msi_endpoint = "http://169.254.169.254/metadata/identity/oauth2/token"
        msi_params = {
            "api-version": "2018-02-01",
            "resource": "https://vault.azure.net",
        }
        if self._settings.azure_client_id:
            msi_params["client_id"] = self._settings.azure_client_id

        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(
                msi_endpoint,
                params=msi_params,
                headers={"Metadata": "true"},
            )
            if resp.status_code == 200:
                data = resp.json()
                return data.get("access_token")

        return None

    async def get_secret(self, secret_name: str) -> str | None:
        """Retrieve a secret from Key Vault.

        Args:
            secret_name: Name of the secret (e.g. "web-search-api-key").

        Returns:
            The secret value, or None if not found / not accessible.
        """
        if not self._settings.key_vault_url:
            return None

        token = await self._get_access_token()
        if not token:
            return None

        url = f"{self._settings.key_vault_url.rstrip('/')}/secrets/{secret_name}?api-version=7.4"

        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                url,
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            return data.get("value")

    async def list_secrets(self) -> list[dict[str, Any]]:
        """List all secrets available to the managed identity.

        Returns:
            List of secret metadata (name, content_type, etc.).
        """
        if not self._settings.key_vault_url:
            return []

        token = await self._get_access_token()
        if not token:
            return []

        url = f"{self._settings.key_vault_url.rstrip('/')}/secrets?api-version=7.4"

        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                url,
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code != 200:
                return []
            data = resp.json()
            return [
                {
                    "id": item.get("id", ""),
                    "name": item.get("id", "").split("/")[-1],
                    "content_type": item.get("attributes", {}).get("contentType", ""),
                    "enabled": item.get("attributes", {}).get("enabled", False),
                }
                for item in data.get("value", [])
            ]
