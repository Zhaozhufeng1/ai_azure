"""Integration tests for McpClient (Phase 3.2).

Tests list_tools() and call_tool() with mocked httpx to verify correct
URL construction, OBO token exchange, header propagation, and error
handling — without requiring actual MCP server deployments.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from stss_shared.mcp_client import McpClient


class TestMcpClientListTools:
    """McpClient.list_tools() should fetch available tools."""

    @pytest.mark.asyncio
    async def test_list_tools_returns_tools(self) -> None:
        """list_tools should return the tools list from the MCP server."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "tools": [
                {"name": "get_pto_policy", "description": "Get PTO policy"},
                {"name": "search_docs", "description": "Search HR documents"},
            ]
        }

        mock_get = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.get = mock_get

            client = McpClient(base_url="http://localhost:8200", bearer_token="test-token")
            tools = await client.list_tools()

        assert len(tools) == 2
        assert tools[0]["name"] == "get_pto_policy"
        assert tools[1]["name"] == "search_docs"

        # Verify URL and headers
        assert mock_get.call_args[0][0] == "http://localhost:8200/tools"
        assert mock_get.call_args[1]["headers"]["Authorization"] == "Bearer test-token"

    @pytest.mark.asyncio
    async def test_list_tools_without_token(self) -> None:
        """list_tools should work without a bearer token."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"tools": []}

        mock_get = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.get = mock_get

            client = McpClient(base_url="http://localhost:8200")
            tools = await client.list_tools()

        assert tools == []
        assert "Authorization" not in mock_get.call_args[1]["headers"]

    @pytest.mark.asyncio
    async def test_list_tools_strips_trailing_slash(self) -> None:
        """Base URL with trailing slash should be normalized."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"tools": []}

        mock_get = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.get = mock_get

            client = McpClient(base_url="http://localhost:8200/")
            await client.list_tools()

        assert mock_get.call_args[0][0] == "http://localhost:8200/tools"

    @pytest.mark.asyncio
    async def test_list_tools_raises_on_http_error(self) -> None:
        """list_tools should raise on non-2xx responses."""
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.raise_for_status.side_effect = Exception("Server error")

        mock_get = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.get = mock_get

            client = McpClient(base_url="http://localhost:8200")
            with pytest.raises(Exception, match="Server error"):
                await client.list_tools()


class TestMcpClientCallTool:
    """McpClient.call_tool() should invoke a tool on the MCP server."""

    @pytest.mark.asyncio
    async def test_call_tool_returns_result(self) -> None:
        """call_tool should return the tool execution result."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "result": "PTO policy allows 20 days per year",
            "tool_used": "get_pto_policy",
        }

        mock_post = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            client = McpClient(base_url="http://localhost:8200", bearer_token="test-token")
            result = await client.call_tool(
                "get_pto_policy",
                {"employee_id": "123"},
                caller_groups=["HR"],
            )

        assert result["result"] == "PTO policy allows 20 days per year"

        # Verify the correct URL, payload, and headers
        assert mock_post.call_args[0][0] == "http://localhost:8200/tools/call"
        assert mock_post.call_args[1]["json"]["name"] == "get_pto_policy"
        assert mock_post.call_args[1]["json"]["arguments"] == {"employee_id": "123"}
        assert mock_post.call_args[1]["json"]["caller_groups"] == ["HR"]
        assert mock_post.call_args[1]["headers"]["Authorization"] == "Bearer test-token"

    @pytest.mark.asyncio
    async def test_call_tool_default_caller_groups(self) -> None:
        """caller_groups should default to empty list when not provided."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"result": "done"}

        mock_post = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            client = McpClient(base_url="http://localhost:8200")
            await client.call_tool("search_docs", {"query": "PTO"})

        assert mock_post.call_args[1]["json"]["caller_groups"] == []

    @pytest.mark.asyncio
    async def test_call_tool_raises_on_http_error(self) -> None:
        """call_tool should raise on non-2xx responses."""
        mock_response = MagicMock()
        mock_response.status_code = 404
        mock_response.raise_for_status.side_effect = Exception("Tool not found")

        mock_post = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            client = McpClient(base_url="http://localhost:8200")
            with pytest.raises(Exception, match="Tool not found"):
                await client.call_tool("nonexistent", {})


class TestMcpClientObo:
    """McpClient exchanges the user token for an MCP token and fails closed."""

    @pytest.mark.asyncio
    async def test_sends_exchanged_token(self) -> None:
        mock_response = MagicMock()
        mock_response.json.return_value = {"tools": []}
        mock_get = AsyncMock(return_value=mock_response)

        with (
            patch(
                "stss_shared.mcp_client.exchange_token", AsyncMock(return_value="mcp-token")
            ) as exchange,
            patch("httpx.AsyncClient") as mock_client,
        ):
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.get = mock_get

            client = McpClient("http://mcp", bearer_token="user-token", target_agent="mcp")
            await client.list_tools()

        exchange.assert_called_once_with("user-token", "api://stss-pilot-mcp/tool_access")
        assert mock_get.call_args.kwargs["headers"]["Authorization"] == "Bearer mcp-token"

    @pytest.mark.asyncio
    async def test_failed_exchange_does_not_forward_user_token(self) -> None:
        from stss_shared.obo import OboError

        with (
            patch(
                "stss_shared.mcp_client.exchange_token",
                AsyncMock(side_effect=OboError("exchange failed")),
            ),
            patch("httpx.AsyncClient") as mock_client,
        ):
            client = McpClient("http://mcp", bearer_token="user-token", target_agent="mcp")
            with pytest.raises(OboError):
                await client.call_tool("ai_search", {"query": "x"})

        mock_client.assert_not_called()
