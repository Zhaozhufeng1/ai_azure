"""Tests for the research specialist agent FastAPI app (Phase 4.5, 4.6).

Tests the /healthz and /a2a/tasks endpoints with mocked auth, content safety,
rate limiter, AOAI client, and MCP client dependencies.

NOTE: validate_token and check_rate_limit are used via FastAPI Depends() in
create_agent_app(), so we use app.dependency_overrides instead of patch.
moderate_text is called directly in the handler body, so patch works for it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from igm_shared.content_safety import ModerationResult, ModerationSeverity


@pytest.fixture(autouse=True)
def _setup_env(clean_env: None) -> None:  # noqa: ARG002
    """Set up environment for research specialist."""
    import os

    os.environ["AZURE_TENANT_ID"] = ""
    os.environ["APIM_BASE_URL"] = "http://test-apim:9000"
    os.environ["APIM_SUBSCRIPTION_KEY"] = "test-key"
    os.environ["AOAI_CHAT_DEPLOYMENT"] = "gpt-4o"
    os.environ["AOAI_API_VERSION"] = "2024-06-01"
    os.environ["MCP_SERVER_URL"] = "http://test-mcp:8200"
    from igm_shared.config import get_settings

    get_settings.cache_clear()


class TestSpecialistResearchHealthz:
    """Research specialist /healthz should return status."""

    def test_healthz(self) -> None:
        """GET /healthz should return ok."""
        from agents.specialist_research.app import app

        with TestClient(app) as client:
            resp = client.get("/healthz")

        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert resp.json()["agent"] == "specialist-research"


class TestSpecialistResearchA2ATasks:
    """Research specialist /a2a/tasks should search the web and answer."""

    @pytest.fixture(autouse=True)
    def _mock_deps(self) -> None:
        """Mock auth, content safety, rate limiter, AOAI, and MCP.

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
        # Use AsyncMock so that ``await moderate_text(...)`` returns the
        # ModerationResult directly (AsyncMock is awaitable and returns
        # its return_value when awaited).
        self._patchers = [
            patch("igm_shared.agent_app.moderate_text", new_callable=AsyncMock),
            patch("agents.specialist_research.app.AoaiClient"),
            patch("agents.specialist_research.app.McpClient"),
        ]
        self._mocks = [p.start() for p in self._patchers]

        # Mock content safety (approve both input and output)
        self._mocks[0].return_value = ModerationResult(
            approved=True, severity=ModerationSeverity.SAFE, reason="", categories=[]
        )

        # Mock AOAI client
        self._mock_aoai = MagicMock()
        self._mock_aoai.chat = AsyncMock()
        self._mocks[1].return_value = self._mock_aoai

        # Mock MCP client
        self._mock_mcp = MagicMock()
        self._mock_mcp.call_tool = AsyncMock()
        self._mocks[2].return_value = self._mock_mcp

        yield
        for p in self._patchers:
            p.stop()

    def _apply_overrides(self, app: object) -> None:
        """Apply dependency overrides to the given app instance."""
        app.dependency_overrides[self._validate_token] = self._override_validate_token
        app.dependency_overrides[self._check_rate_limit] = self._override_check_rate_limit

    def test_a2a_tasks_returns_web_answer(self) -> None:
        """POST /a2a/tasks should search the web and return an answer."""
        # MCP web search returns results
        self._mock_mcp.call_tool.return_value = {
            "results": [
                {
                    "name": "PTO Industry Standards",
                    "snippet": "Industry average PTO is 15 days per year.",
                    "url": "https://example.com/pto",
                },
            ]
        }

        # AOAI returns an answer
        self._mock_aoai.chat.return_value = "Industry average PTO is 15 days per year."

        from agents.specialist_research.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/a2a/tasks",
                json={
                    "message": {"role": "user", "content": "What is the average PTO?"},
                    "task_id": "task-123",
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "completed"
        assert "15 days" in data["content"]

        # Verify MCP was called with web_search tool
        self._mock_mcp.call_tool.assert_called_once_with(
            "web_search",
            {"query": "What is the average PTO?", "count": 5},
        )

    def test_a2a_tasks_uses_grounded_answer_and_sources(self) -> None:
        """web_search's Bing-grounded answer and cited sources reach the LLM."""
        self._mock_mcp.call_tool.return_value = {
            "answer": "Industry average PTO is 15 days per year.",
            "sources": [{"name": "SHRM", "url": "https://example.com/shrm"}],
        }
        self._mock_aoai.chat.return_value = "About 15 days."

        from agents.specialist_research.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/a2a/tasks",
                json={
                    "message": {"role": "user", "content": "What is the average PTO?"},
                    "task_id": "task-124",
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        prompt = self._mock_aoai.chat.call_args.args[0][1]["content"]
        assert "Industry average PTO is 15 days per year." in prompt
        assert "SHRM (https://example.com/shrm)" in prompt

    def test_a2a_tasks_handles_empty_web_results(self) -> None:
        """When web search returns no results, should answer based on empty context."""
        self._mock_mcp.call_tool.return_value = {"results": []}
        self._mock_aoai.chat.return_value = "I couldn't find any information on that topic."

        from agents.specialist_research.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/a2a/tasks",
                json={
                    "message": {"role": "user", "content": "Unknown topic"},
                    "task_id": "task-empty",
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert "couldn't find" in data["content"]
