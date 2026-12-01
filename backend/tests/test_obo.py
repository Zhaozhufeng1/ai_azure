"""Tests for OBO token exchange (Phase 2.8).

Tests exchange_token() client authentication (federated managed identity or
client secret), fail-closed behavior, caching, and get_obo_scope_for_agent().
"""

from __future__ import annotations

import os
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import stss_shared.obo as obo
import pytest
from stss_shared.obo import OboError, exchange_token, get_obo_scope_for_agent

MCP_SCOPE = "api://stss-pilot-mcp/tool_access"


@pytest.fixture(autouse=True)
def _env(clean_env: None) -> None:  # noqa: ARG001
    os.environ["AZURE_TENANT_ID"] = "test-tenant"
    os.environ["AZURE_CLIENT_ID"] = "mi-client-id"
    os.environ["AGENTS_APP_CLIENT_ID"] = "agents-app-id"
    _clear_settings()
    obo._token_cache.clear()


def _clear_settings() -> None:
    from stss_shared.config import get_settings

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


def _patch_posts(*responses: Any) -> tuple[Any, AsyncMock]:
    """httpx.AsyncClient whose post returns (or raises) each of `responses` in turn."""
    post = AsyncMock(side_effect=list(responses))
    patcher = patch("httpx.AsyncClient")
    client = patcher.start()
    instance = AsyncMock()
    client.return_value.__aenter__.return_value = instance
    instance.post = post
    return patcher, post


def _throttled(retry_after: str | None = "2") -> MagicMock:
    resp = _response(429, {"error": "temporarily_unavailable"})
    resp.headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return resp


class TestExchangeTokenAtScale:
    """Entra's token endpoint throttles: share, keep and retry exchanges."""

    @pytest.fixture(autouse=True)
    def _assertion(self) -> Any:
        with patch.object(obo, "_client_assertion", AsyncMock(return_value="mi-assertion")):
            yield

    @pytest.mark.asyncio
    async def test_concurrent_callers_share_one_exchange(self) -> None:
        import asyncio

        release = asyncio.Event()

        async def slow_post(*_: Any, **__: Any) -> MagicMock:
            await release.wait()
            return _response()

        patcher = patch("httpx.AsyncClient")
        client = patcher.start()
        instance = AsyncMock()
        client.return_value.__aenter__.return_value = instance
        instance.post = AsyncMock(side_effect=slow_post)
        try:
            calls = [asyncio.create_task(exchange_token("user-token", MCP_SCOPE)) for _ in range(5)]
            await asyncio.sleep(0)
            release.set()
            tokens = await asyncio.gather(*calls)
        finally:
            patcher.stop()

        assert tokens == ["mcp-token"] * 5
        assert instance.post.await_count == 1
        assert obo._inflight == {}

    @pytest.mark.asyncio
    async def test_a_cancelled_caller_does_not_cancel_the_others(self) -> None:
        import asyncio

        release = asyncio.Event()

        async def slow_post(*_: Any, **__: Any) -> MagicMock:
            await release.wait()
            return _response()

        patcher = patch("httpx.AsyncClient")
        client = patcher.start()
        instance = AsyncMock()
        client.return_value.__aenter__.return_value = instance
        instance.post = AsyncMock(side_effect=slow_post)
        try:
            first = asyncio.create_task(exchange_token("user-token", MCP_SCOPE))
            second = asyncio.create_task(exchange_token("user-token", MCP_SCOPE))
            await asyncio.sleep(0)
            first.cancel()
            release.set()
            assert await second == "mcp-token"
        finally:
            patcher.stop()

    @pytest.mark.asyncio
    async def test_retries_a_throttled_exchange_after_retry_after(self) -> None:
        patcher, post = _patch_posts(_throttled("2"), _response())
        sleep = AsyncMock()
        try:
            with patch.object(obo.asyncio, "sleep", sleep):
                assert await exchange_token("user-token", MCP_SCOPE) == "mcp-token"
        finally:
            patcher.stop()
        assert post.await_count == 2
        sleep.assert_awaited_once_with(2.0)

    @pytest.mark.asyncio
    async def test_retry_wait_is_capped_and_backs_off_without_retry_after(self) -> None:
        patcher, _ = _patch_posts(_throttled("120"), _throttled(None), _response())
        sleep = AsyncMock()
        try:
            with patch.object(obo.asyncio, "sleep", sleep):
                await exchange_token("user-token", MCP_SCOPE)
        finally:
            patcher.stop()
        assert [c.args[0] for c in sleep.await_args_list] == [10.0, 1.0]

    @pytest.mark.asyncio
    async def test_gives_up_after_the_retries(self) -> None:
        patcher, post = _patch_posts(*[_throttled("1") for _ in range(4)])
        try:
            with patch.object(obo.asyncio, "sleep", AsyncMock()):
                with pytest.raises(OboError, match="429"):
                    await exchange_token("user-token", MCP_SCOPE)
        finally:
            patcher.stop()
        assert post.await_count == 4  # the first try and 3 retries

    @pytest.mark.asyncio
    async def test_retries_network_errors(self) -> None:
        import httpx

        patcher, post = _patch_posts(httpx.ConnectError("reset"), _response())
        try:
            with patch.object(obo.asyncio, "sleep", AsyncMock()):
                assert await exchange_token("user-token", MCP_SCOPE) == "mcp-token"
        finally:
            patcher.stop()
        assert post.await_count == 2

    @pytest.mark.asyncio
    async def test_does_not_retry_a_rejected_exchange(self) -> None:
        patcher, post = _patch_posts(_response(400, {"error": "invalid_grant"}))
        try:
            with pytest.raises(OboError, match="400"):
                await exchange_token("user-token", MCP_SCOPE)
        finally:
            patcher.stop()
        assert post.await_count == 1

    @pytest.mark.asyncio
    async def test_full_cache_drops_the_least_recently_used(self) -> None:
        with patch.object(obo, "_MAX_CACHE_ENTRIES", 2):
            patcher, post = _patch_posts(
                _response(body={"access_token": "a"}),
                _response(body={"access_token": "b"}),
                _response(body={"access_token": "c"}),
                _response(body={"access_token": "b2"}),
            )
            try:
                await exchange_token("user-a", MCP_SCOPE)
                await exchange_token("user-b", MCP_SCOPE)
                assert await exchange_token("user-a", MCP_SCOPE) == "a"  # a is now recent
                await exchange_token("user-c", MCP_SCOPE)  # evicts b, not everyone
                assert await exchange_token("user-a", MCP_SCOPE) == "a"
                assert await exchange_token("user-b", MCP_SCOPE) == "b2"
            finally:
                patcher.stop()
        assert post.await_count == 4
