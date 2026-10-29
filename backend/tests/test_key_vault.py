"""Integration tests for KeyVaultClient (Phase 3.3).

Tests get_secret() and list_secrets() with mocked httpx to verify correct
URL construction, MSI token acquisition, and error handling — without
requiring actual Azure Key Vault deployments.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from igm_shared.key_vault import KeyVaultClient


@pytest.fixture(autouse=True)
def _setup_env(clean_env: None) -> None:  # noqa: ARG002
    """Set up environment variables for Key Vault."""
    import os

    os.environ["KEY_VAULT_URL"] = "https://test-vault.vault.azure.net"
    os.environ["AZURE_CLIENT_ID"] = "test-msi-client-id"
    from igm_shared.config import get_settings

    get_settings.cache_clear()


class TestKeyVaultClientGetSecret:
    """KeyVaultClient.get_secret() should retrieve a secret value."""

    @pytest.mark.asyncio
    async def test_get_secret_returns_value(self) -> None:
        """get_secret should return the secret value on success."""
        # Mock MSI token endpoint
        msi_response = MagicMock()
        msi_response.status_code = 200
        msi_response.json.return_value = {"access_token": "msi-token-abc"}

        # Mock Key Vault secret endpoint
        secret_response = MagicMock()
        secret_response.status_code = 200
        secret_response.json.return_value = {"value": "my-secret-value"}

        mock_get = AsyncMock()
        mock_get.side_effect = [msi_response, secret_response]

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.get = mock_get

            client = KeyVaultClient()
            result = await client.get_secret("web-search-api-key")

        assert result == "my-secret-value"

        # First call should be MSI endpoint
        assert "169.254.169.254" in mock_get.call_args_list[0][0][0]
        # Second call should be Key Vault
        assert "test-vault.vault.azure.net" in mock_get.call_args_list[1][0][0]
        assert "secrets/web-search-api-key" in mock_get.call_args_list[1][0][0]

    @pytest.mark.asyncio
    async def test_get_secret_returns_none_when_msi_fails(self) -> None:
        """get_secret should return None if MSI token acquisition fails."""
        msi_response = MagicMock()
        msi_response.status_code = 400

        mock_get = AsyncMock(return_value=msi_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.get = mock_get

            client = KeyVaultClient()
            result = await client.get_secret("web-search-api-key")

        assert result is None

    @pytest.mark.asyncio
    async def test_get_secret_returns_none_when_secret_not_found(self) -> None:
        """get_secret should return None if the secret doesn't exist."""
        msi_response = MagicMock()
        msi_response.status_code = 200
        msi_response.json.return_value = {"access_token": "msi-token-abc"}

        secret_response = MagicMock()
        secret_response.status_code = 404

        mock_get = AsyncMock()
        mock_get.side_effect = [msi_response, secret_response]

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.get = mock_get

            client = KeyVaultClient()
            result = await client.get_secret("nonexistent-secret")

        assert result is None

    @pytest.mark.asyncio
    async def test_get_secret_returns_none_when_no_vault_url(self) -> None:
        """get_secret should return None if KEY_VAULT_URL is not set."""
        import os

        os.environ["KEY_VAULT_URL"] = ""
        from igm_shared.config import get_settings

        get_settings.cache_clear()

        client = KeyVaultClient()
        result = await client.get_secret("any-secret")
        assert result is None


class TestKeyVaultClientListSecrets:
    """KeyVaultClient.list_secrets() should list available secrets."""

    @pytest.mark.asyncio
    async def test_list_secrets_returns_metadata(self) -> None:
        """list_secrets should return secret metadata."""
        msi_response = MagicMock()
        msi_response.status_code = 200
        msi_response.json.return_value = {"access_token": "msi-token-abc"}

        list_response = MagicMock()
        list_response.status_code = 200
        list_response.json.return_value = {
            "value": [
                {
                    "id": "https://test-vault.vault.azure.net/secrets/web-search-api-key",
                    "attributes": {"contentType": "application/json", "enabled": True},
                },
                {
                    "id": "https://test-vault.vault.azure.net/secrets/db-password",
                    "attributes": {"contentType": "text/plain", "enabled": True},
                },
            ]
        }

        mock_get = AsyncMock()
        mock_get.side_effect = [msi_response, list_response]

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.get = mock_get

            client = KeyVaultClient()
            secrets = await client.list_secrets()

        assert len(secrets) == 2
        assert secrets[0]["name"] == "web-search-api-key"
        assert secrets[0]["enabled"] is True
        assert secrets[1]["name"] == "db-password"

    @pytest.mark.asyncio
    async def test_list_secrets_returns_empty_when_no_vault(self) -> None:
        """list_secrets should return empty list if KEY_VAULT_URL is not set."""
        import os

        os.environ["KEY_VAULT_URL"] = ""
        from igm_shared.config import get_settings

        get_settings.cache_clear()

        client = KeyVaultClient()
        result = await client.list_secrets()
        assert result == []
