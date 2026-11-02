"""Azure Key Vault client for reading secrets directly (not through APIM).

Tokens come from DefaultAzureCredential: the app's user-assigned managed
identity in Container Apps (AZURE_CLIENT_ID), your `az login` locally. The
identity needs "Key Vault Secrets User" on the vault (Key Vault RBAC).

Not used by the services today (the MCP key_vault tool has its own client,
which applies KEY_VAULT_SECRET_POLICY); kept as a shared helper for direct reads.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from .config import get_settings

logger = logging.getLogger(__name__)

_VAULT_SCOPE = "https://vault.azure.net/.default"
_credential: Any = None


async def _vault_token() -> str | None:
    """Key Vault access token, or None if no credential is available."""
    global _credential
    try:
        if _credential is None:
            # Sync credential (the aio variant needs aiohttp); reused for its
            # token cache. Picks up AZURE_CLIENT_ID for a user-assigned identity.
            from azure.identity import DefaultAzureCredential

            _credential = DefaultAzureCredential()
        token = await asyncio.to_thread(_credential.get_token, _VAULT_SCOPE)
        return token.token
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not get a Key Vault token: %s", exc)
        return None


class KeyVaultClient:
    """Client for reading secrets from Azure Key Vault.

    Authenticates with `bearer_token` if given, else DefaultAzureCredential
    (managed identity in Azure, `az login` locally).
    """

    def __init__(self, bearer_token: str | None = None) -> None:
        self._settings = get_settings()
        self._token = bearer_token

    async def _get_access_token(self) -> str | None:
        """Bearer token for Key Vault: the one passed in, else DefaultAzureCredential."""
        if not self._settings.key_vault_url:
            return None
        return self._token or await _vault_token()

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
