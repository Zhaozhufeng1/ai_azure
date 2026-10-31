"""Tests for the MCP server FastAPI app (Phase 4.7–4.9).

Tests the /healthz, /tools, and /tools/call endpoints with mocked auth,
content safety, rate limiter, and tool implementations.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from igm_shared.content_safety import ModerationResult, ModerationSeverity


@pytest.fixture(autouse=True)
def _setup_env(clean_env: None) -> None:  # noqa: ARG002
    """Set up environment for MCP server."""
    import os

    os.environ["AZURE_TENANT_ID"] = ""
    os.environ["APIM_BASE_URL"] = "http://test-apim:9000"
    os.environ["APIM_SUBSCRIPTION_KEY"] = "test-key"
    os.environ["AOAI_CHAT_DEPLOYMENT"] = "gpt-4o"
    os.environ["AOAI_API_VERSION"] = "2024-06-01"
    os.environ["MCP_SERVER_URL"] = "http://test-mcp:8200"
    from igm_shared.config import get_settings

    get_settings.cache_clear()


class TestMcpServerHealthz:
    """MCP server /healthz should return status."""

    def test_healthz(self) -> None:
        """GET /healthz should return ok."""
        from mcp_server.app import app

        with TestClient(app) as client:
            resp = client.get("/healthz")

        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"


class TestMcpServerListTools:
    """MCP server /tools should list available tools."""

    def test_list_tools(self) -> None:
        """GET /tools should return the tool schemas."""
        from mcp_server.app import app

        with TestClient(app) as client:
            resp = client.get("/tools")

        assert resp.status_code == 200
        data = resp.json()
        assert "tools" in data
        tool_names = [t["name"] for t in data["tools"]]
        assert "ai_search" in tool_names
        assert "web_search" in tool_names
        assert "key_vault" in tool_names
        assert "storage_docs" in tool_names


class TestMcpServerCallTool:
    """MCP server /tools/call should invoke tools."""

    @pytest.fixture(autouse=True)
    def _mock_deps(self) -> None:
        """Mock auth, content safety, rate limiter, and tool implementations.

        Uses app.dependency_overrides for validate_token and check_rate_limit
        (used via Depends() in route signatures) because unittest.mock.patch
        on the importing module doesn't intercept FastAPI's Depends().
        Uses unittest.mock.patch for moderate_text (called directly in the
        handler body, not through Depends()).
        """
        from igm_shared.auth import CallerContext, validate_token
        from igm_shared.rate_limiter import check_rate_limit

        self._caller_context = CallerContext(
            subject="test-user",
            name="Test User",
            oid="test-oid",
            groups=["HR"],
            raw_token="test-token",
        )

        async def _override_validate_token() -> CallerContext:
            return self._caller_context

        async def _override_check_rate_limit() -> None:
            return None

        self._override_validate_token = _override_validate_token
        self._override_check_rate_limit = _override_check_rate_limit
        self._validate_token = validate_token
        self._check_rate_limit = check_rate_limit

        # moderate_text is called directly (not via Depends), so patch works.
        self._patchers = [
            patch("mcp_server.app.moderate_text", new_callable=AsyncMock),
            patch("mcp_server.tools.ai_search.run", new_callable=AsyncMock),
            patch("mcp_server.tools.web_search.run", new_callable=AsyncMock),
            patch("mcp_server.tools.key_vault.run", new_callable=AsyncMock),
            patch("mcp_server.tools.storage_docs.run", new_callable=AsyncMock),
        ]
        self._mocks = [p.start() for p in self._patchers]

        # Mock content safety (approve) - use real ModerationResult with enum
        self._mocks[0].return_value = ModerationResult(
            approved=True, severity=ModerationSeverity.SAFE, reason="", categories=[]
        )

        # Mock tool implementations
        self._mock_ai_search = self._mocks[1]
        self._mock_web_search = self._mocks[2]
        self._mock_key_vault = self._mocks[3]
        self._mock_storage_docs = self._mocks[4]

        yield
        for p in self._patchers:
            p.stop()

    def _apply_overrides(self, app: object) -> None:
        """Apply dependency overrides to the given app instance."""
        app.dependency_overrides[self._validate_token] = self._override_validate_token
        app.dependency_overrides[self._check_rate_limit] = self._override_check_rate_limit

    def test_call_ai_search_tool(self) -> None:
        """POST /tools/call with ai_search should invoke the search tool."""
        self._mock_ai_search.return_value = {
            "results": [
                {"id": "1", "title": "PTO Policy", "content": "PTO policy allows 20 days."}
            ],
        }

        from mcp_server.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "ai_search",
                    "arguments": {"query": "PTO policy", "top": 5},
                    "caller_groups": ["HR"],
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert len(data["results"]) == 1
        assert data["results"][0]["title"] == "PTO Policy"

        # Verify tool was called with correct arguments
        self._mock_ai_search.assert_called_once()
        # First positional arg is the arguments dict
        assert self._mock_ai_search.call_args[0][0]["query"] == "PTO policy"
        assert self._mock_ai_search.call_args[1]["caller_groups"] == ["HR"]

    def test_body_caller_groups_are_ignored(self) -> None:
        """Groups come only from the validated token, never from the request body."""
        self._caller_context.groups = []  # e.g. token without a groups claim
        self._mock_ai_search.return_value = {"results": []}

        from mcp_server.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "ai_search",
                    "arguments": {"query": "salaries"},
                    "caller_groups": ["Executives", "HR"],
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        assert self._mock_ai_search.call_args[1]["caller_groups"] == []

    def test_call_web_search_tool(self) -> None:
        """POST /tools/call with web_search should invoke the web search tool."""
        self._mock_web_search.return_value = {
            "results": [{"name": "Result 1", "snippet": "Snippet 1", "url": "https://example.com"}],
        }

        from mcp_server.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "web_search",
                    "arguments": {"query": "industry PTO average", "count": 5},
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert len(data["results"]) == 1

        self._mock_web_search.assert_called_once()
        # First positional arg is the arguments dict
        assert self._mock_web_search.call_args[0][0]["query"] == "industry PTO average"

    def test_call_key_vault_tool(self) -> None:
        """POST /tools/call with key_vault should invoke the key vault tool."""
        self._mock_key_vault.return_value = {
            "results": [{"name": "web-search-api-key", "enabled": True}],
        }

        from mcp_server.app import app

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "key_vault",
                    "arguments": {"action": "list"},
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert len(data["results"]) == 1

        self._mock_key_vault.assert_called_once()

    def test_call_storage_docs_tool(self) -> None:
        """POST /tools/call with storage_docs should invoke the storage docs tool."""
        self._mock_storage_docs.return_value = {
            "results": [{"name": "document.pdf", "url": "https://storage.example.com/doc.pdf"}],
        }

        from mcp_server.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "storage_docs",
                    "arguments": {"action": "list"},
                    "caller_groups": ["HR"],
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert len(data["results"]) == 1

        self._mock_storage_docs.assert_called_once()

    def test_call_unknown_tool_returns_error(self) -> None:
        """POST /tools/call with an unknown tool should return an error."""
        from mcp_server.app import app

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "nonexistent_tool",
                    "arguments": {},
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert "error" in data
        assert "unknown tool" in data["error"]

    def test_call_tool_rejects_moderated_input(self) -> None:
        """POST /tools/call should reject input that fails moderation."""
        self._mocks[0].return_value = ModerationResult(
            approved=False,
            severity=ModerationSeverity.HIGH,
            reason="Harmful content detected",
            categories=["harm"],
        )

        from mcp_server.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/tools/call",
                json={
                    "name": "ai_search",
                    "arguments": {"query": "bad content"},
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert "error" in data
        assert "Harmful content" in data["error"]
