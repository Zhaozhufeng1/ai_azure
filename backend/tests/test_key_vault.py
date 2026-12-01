"""Integration tests for KeyVaultClient (Phase 3.3).

Tests get_secret() and list_secrets() with mocked httpx and a mocked token
source to verify URL construction, token handling and error handling, without
an actual Azure Key Vault. Tokens come from DefaultAzureCredential (not IMDS,
which Container Apps does not provide).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from stss_shared.key_vault import KeyVaultClient


@pytest.fixture(autouse=True)
def _setup_env(clean_env: None) -> None:  # noqa: ARG002
    """Set up environment variables for Key Vault."""
    import os

    os.environ["KEY_VAULT_URL"] = "https://test-vault.vault.azure.net"
    os.environ["AZURE_CLIENT_ID"] = "test-msi-client-id"
    from stss_shared.config import get_settings

    get_settings.cache_clear()


def _vault(*responses: MagicMock) -> tuple[MagicMock, AsyncMock]:
    """Patch httpx.AsyncClient; its get() returns `responses` in order."""
    patcher = patch("httpx.AsyncClient")
    client_cls = patcher.start()
    instance = AsyncMock()
    instance.get = AsyncMock(side_effect=list(responses))
    client_cls.return_value.__aenter__.return_value = instance
    return patcher, instance.get


def _response(status: int, body: dict | None = None) -> MagicMock:
    response = MagicMock(status_code=status)
    response.json.return_value = body or {}
    return response


class TestKeyVaultClientGetSecret:
    """KeyVaultClient.get_secret() should retrieve a secret value."""

    @pytest.mark.asyncio
    async def test_get_secret_returns_value(self) -> None:
        """get_secret should call the vault with the credential's token."""
        patcher, get = _vault(_response(200, {"value": "my-secret-value"}))
        try:
            with patch("stss_shared.key_vault._vault_token", AsyncMock(return_value="tok-abc")):
                result = await KeyVaultClient().get_secret("web-search-api-key")
        finally:
            patcher.stop()

        assert result == "my-secret-value"
        url = get.call_args.args[0]
        assert url.startswith("https://test-vault.vault.azure.net/secrets/web-search-api-key")
        assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer tok-abc"

    @pytest.mark.asyncio
    async def test_get_secret_returns_none_when_token_unavailable(self) -> None:
        """get_secret should return None (and not call the vault) without a token."""
        patcher, get = _vault()
        try:
            with patch("stss_shared.key_vault._vault_token", AsyncMock(return_value=None)):
                result = await KeyVaultClient().get_secret("web-search-api-key")
        finally:
            patcher.stop()

        assert result is None
        get.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_secret_returns_none_when_secret_not_found(self) -> None:
        """get_secret should return None if the secret doesn't exist."""
        patcher, _ = _vault(_response(404))
        try:
            with patch("stss_shared.key_vault._vault_token", AsyncMock(return_value="tok-abc")):
                result = await KeyVaultClient().get_secret("nonexistent-secret")
        finally:
            patcher.stop()

        assert result is None

    @pytest.mark.asyncio
    async def test_get_secret_returns_none_when_no_vault_url(self) -> None:
        """get_secret should return None if KEY_VAULT_URL is not set."""
        import os

        os.environ["KEY_VAULT_URL"] = ""
        from stss_shared.config import get_settings

        get_settings.cache_clear()

        result = await KeyVaultClient().get_secret("any-secret")
        assert result is None


class TestKeyVaultClientListSecrets:
    """KeyVaultClient.list_secrets() should list available secrets."""

    @pytest.mark.asyncio
    async def test_list_secrets_returns_metadata(self) -> None:
        """list_secrets should return secret metadata."""
        listing = _response(
            200,
            {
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
            },
        )
        patcher, _ = _vault(listing)
        try:
            with patch("stss_shared.key_vault._vault_token", AsyncMock(return_value="tok-abc")):
                secrets = await KeyVaultClient().list_secrets()
        finally:
            patcher.stop()

        assert len(secrets) == 2
        assert secrets[0]["name"] == "web-search-api-key"
        assert secrets[0]["enabled"] is True
        assert secrets[1]["name"] == "db-password"

    @pytest.mark.asyncio
    async def test_list_secrets_returns_empty_when_no_vault(self) -> None:
        """list_secrets should return empty list if KEY_VAULT_URL is not set."""
        import os

        os.environ["KEY_VAULT_URL"] = ""
        from stss_shared.config import get_settings

        get_settings.cache_clear()

        result = await KeyVaultClient().list_secrets()
        assert result == []
