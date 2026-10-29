"""Tests for OBO token exchange (Phase 2.8).

Tests exchange_token() with various configurations and the
get_obo_scope_for_agent() helper.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from igm_shared.obo import exchange_token, get_obo_scope_for_agent


class TestExchangeToken:
    """exchange_token() should handle OBO flow correctly."""

    @pytest.mark.asyncio
    async def test_returns_none_when_no_tenant(self, clean_env: None) -> None:  # noqa: ARG002
        """Without tenant_id configured, OBO is not possible."""
        import os

        os.environ["AZURE_TENANT_ID"] = ""
        os.environ["AZURE_CLIENT_ID"] = ""
        from igm_shared.config import get_settings

        get_settings.cache_clear()

        result = await exchange_token("user-token", "api://scope/test")
        assert result is None

    @pytest.mark.asyncio
    async def test_successful_exchange(self, clean_env: None) -> None:  # noqa: ARG002
        """With tenant and client configured, should exchange token."""
        import os

        os.environ["AZURE_TENANT_ID"] = "test-tenant"
        os.environ["AZURE_CLIENT_ID"] = "test-client"
        from igm_shared.config import get_settings

        get_settings.cache_clear()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"access_token": "exchanged-token-123"}

        mock_post = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            result = await exchange_token("user-token", "api://igm-pilot-agents/agent_access")

        assert result == "exchanged-token-123"

    @pytest.mark.asyncio
    async def test_failed_exchange_returns_none(self, clean_env: None) -> None:  # noqa: ARG002
        """Non-200 response should return None."""
        import os

        os.environ["AZURE_TENANT_ID"] = "test-tenant"
        os.environ["AZURE_CLIENT_ID"] = "test-client"
        from igm_shared.config import get_settings

        get_settings.cache_clear()

        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.json.return_value = {"error": "invalid_grant"}

        mock_post = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            result = await exchange_token("invalid-token", "api://scope/test")

        assert result is None

    @pytest.mark.asyncio
    async def test_sends_correct_payload(self, clean_env: None) -> None:  # noqa: ARG002
        """Should send the correct OBO request payload."""
        import os

        os.environ["AZURE_TENANT_ID"] = "test-tenant"
        os.environ["AZURE_CLIENT_ID"] = "test-client"
        os.environ["AZURE_CLIENT_SECRET"] = "test-secret"
        from igm_shared.config import get_settings

        get_settings.cache_clear()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"access_token": "new-token"}

        mock_post = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            await exchange_token("user-token-abc", "api://scope/agent_access")

            # Verify the correct URL and data were sent
            mock_post.assert_called_once()
            call_url = mock_post.call_args[0][0]
            call_kwargs = mock_post.call_args[1]
            assert "login.microsoftonline.com" in call_url
            assert (
                call_kwargs["data"]["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
            )
            assert call_kwargs["data"]["assertion"] == "user-token-abc"
            assert call_kwargs["data"]["scope"] == "api://scope/agent_access"
            assert call_kwargs["data"]["client_id"] == "test-client"
            assert call_kwargs["data"]["client_secret"] == "test-secret"


class TestGetOboScopeForAgent:
    """get_obo_scope_for_agent() should return the correct scope."""

    def test_returns_shared_scope(self) -> None:
        """All agents use the same shared scope in ABAC model."""
        scope = get_obo_scope_for_agent("hr")
        assert scope == "api://igm-pilot-agents/agent_access"

    def test_same_scope_for_all_agents(self) -> None:
        scope_hr = get_obo_scope_for_agent("hr")
        scope_research = get_obo_scope_for_agent("research")
        scope_supervisor = get_obo_scope_for_agent("supervisor")
        assert scope_hr == scope_research == scope_supervisor
