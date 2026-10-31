"""Tests for OBO token exchange (Phase 2.8).

Tests exchange_token() client authentication (federated managed identity or
client secret), fail-closed behavior, caching, and get_obo_scope_for_agent().
"""

from __future__ import annotations

import os
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import igm_shared.obo as obo
import pytest
from igm_shared.obo import OboError, exchange_token, get_obo_scope_for_agent

MCP_SCOPE = "api://igm-pilot-mcp/tool_access"


@pytest.fixture(autouse=True)
def _env(clean_env: None) -> None:  # noqa: ARG001
    os.environ["AZURE_TENANT_ID"] = "test-tenant"
    os.environ["AZURE_CLIENT_ID"] = "mi-client-id"
    os.environ["AGENTS_APP_CLIENT_ID"] = "agents-app-id"
    _clear_settings()
    obo._token_cache.clear()


def _clear_settings() -> None:
    from igm_shared.config import get_settings

    get_settings.cache_clear()


def _response(status_code: int = 200, body: dict[str, Any] | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = body if body is not None else {"access_token": "mcp-token"}
    return resp


def _patch_post(response: MagicMock) -> tuple[Any, AsyncMock]:
    post = AsyncMock(return_value=response)
    patcher = patch("httpx.AsyncClient")
    client = patcher.start()
    instance = AsyncMock()
    client.return_value.__aenter__.return_value = instance
    instance.post = post
    return patcher, post


class TestExchangeTokenLocalDev:
    @pytest.mark.asyncio
    async def test_returns_none_without_tenant(self) -> None:
        """Local dev without a tenant: no exchange, callers forward the token."""
        os.environ["AZURE_TENANT_ID"] = ""
        _clear_settings()
        assert await exchange_token("user-token", MCP_SCOPE) is None

    @pytest.mark.asyncio
    async def test_raises_without_agents_app_client_id(self) -> None:
        os.environ["AGENTS_APP_CLIENT_ID"] = ""
        _clear_settings()
        with pytest.raises(OboError, match="AGENTS_APP_CLIENT_ID"):
            await exchange_token("user-token", MCP_SCOPE)


class TestExchangeTokenManagedIdentity:
    @pytest.mark.asyncio
    async def test_uses_federated_client_assertion(self) -> None:
        """In Azure the agents app authenticates with a managed identity assertion."""
        patcher, post = _patch_post(_response())
        try:
            with patch.object(obo, "_client_assertion", AsyncMock(return_value="mi-assertion")):
                token = await exchange_token("user-token", MCP_SCOPE)
        finally:
            patcher.stop()

        assert token == "mcp-token"
        data = post.call_args.kwargs["data"]
        assert data["client_id"] == "agents-app-id"  # the app registration, not the MI
        assert data["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
        assert data["requested_token_use"] == "on_behalf_of"
        assert data["assertion"] == "user-token"
        assert data["scope"] == MCP_SCOPE
        assert data["client_assertion"] == "mi-assertion"
        assert (
            data["client_assertion_type"]
            == "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
        )
        assert "client_secret" not in data
        assert "test-tenant" in post.call_args.args[0]

    @pytest.mark.asyncio
    async def test_client_assertion_requests_token_exchange_audience(self) -> None:
        credential = MagicMock()
        credential.get_token.return_value = MagicMock(token="mi-assertion")
        with patch.object(obo, "_mi_credential", credential):
            assert await obo._client_assertion() == "mi-assertion"
        credential.get_token.assert_called_once_with("api://AzureADTokenExchange/.default")

    @pytest.mark.asyncio
    async def test_assertion_failure_raises(self) -> None:
        failing = AsyncMock(side_effect=RuntimeError("IMDS unavailable"))
        with patch.object(obo, "_client_assertion", failing):
            with pytest.raises(OboError, match="IMDS unavailable"):
                await exchange_token("user-token", MCP_SCOPE)


class TestExchangeTokenClientSecret:
    @pytest.mark.asyncio
    async def test_uses_client_secret_when_set(self) -> None:
        os.environ["AZURE_CLIENT_SECRET"] = "dev-secret"
        _clear_settings()
        patcher, post = _patch_post(_response())
        try:
            await exchange_token("user-token", MCP_SCOPE)
        finally:
            patcher.stop()

        data = post.call_args.kwargs["data"]
        assert data["client_secret"] == "dev-secret"
        assert "client_assertion" not in data


class TestExchangeTokenFailClosed:
    @pytest.mark.asyncio
    async def test_failed_exchange_raises(self) -> None:
        """A rejected exchange must raise, never fall back to the user token."""
        body = {"error": "invalid_grant", "error_description": "AADSTS50013: bad assertion"}
        patcher, _ = _patch_post(_response(400, body))
        try:
            with patch.object(obo, "_client_assertion", AsyncMock(return_value="a")):
                with pytest.raises(OboError, match="AADSTS50013"):
                    await exchange_token("user-token", MCP_SCOPE)
        finally:
            patcher.stop()


class TestExchangeTokenCache:
    @pytest.mark.asyncio
    async def test_reuses_token_until_expiry(self) -> None:
        patcher, post = _patch_post(_response(body={"access_token": "t1", "expires_in": 3600}))
        try:
            with patch.object(obo, "_client_assertion", AsyncMock(return_value="a")):
                first = await exchange_token("user-token", MCP_SCOPE)
                second = await exchange_token("user-token", MCP_SCOPE)
        finally:
            patcher.stop()

        assert first == second == "t1"
        post.assert_called_once()

    @pytest.mark.asyncio
    async def test_cache_is_per_user_token(self) -> None:
        patcher, post = _patch_post(_response())
        try:
            with patch.object(obo, "_client_assertion", AsyncMock(return_value="a")):
                await exchange_token("user-a", MCP_SCOPE)
                await exchange_token("user-b", MCP_SCOPE)
        finally:
            patcher.stop()

        assert post.call_count == 2

    @pytest.mark.asyncio
    async def test_expired_token_is_refreshed(self) -> None:
        # expires_in below the refresh skew: cached already expired.
        patcher, post = _patch_post(_response(body={"access_token": "t", "expires_in": 30}))
        try:
            with patch.object(obo, "_client_assertion", AsyncMock(return_value="a")):
                await exchange_token("user-token", MCP_SCOPE)
                await exchange_token("user-token", MCP_SCOPE)
        finally:
            patcher.stop()

        assert post.call_count == 2


class TestGetOboScopeForAgent:
    def test_mcp_uses_mcp_scope(self) -> None:
        assert get_obo_scope_for_agent("mcp") == MCP_SCOPE

    def test_mcp_scope_from_env(self) -> None:
        os.environ["MCP_API_SCOPE"] = "api://other-mcp/tool_access"
        _clear_settings()
        assert get_obo_scope_for_agent("mcp") == "api://other-mcp/tool_access"

    @pytest.mark.parametrize("agent", ["supervisor", "hr", "research"])
    def test_peer_agents_need_no_exchange(self, agent: str) -> None:
        assert get_obo_scope_for_agent(agent) is None
