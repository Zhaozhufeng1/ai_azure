"""Tests for the supervisor agent FastAPI app (Phase 4.1, 4.2).

Tests the /healthz and /a2a/tasks endpoints with mocked auth, content safety,
rate limiter, AOAI client, and WorkflowOrchestrator dependencies.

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
    """Set up environment for supervisor."""
    import os

    os.environ["AZURE_TENANT_ID"] = ""
    os.environ["APIM_BASE_URL"] = "http://test-apim:9000"
    os.environ["AOAI_CHAT_DEPLOYMENT"] = "gpt-4o"
    os.environ["AOAI_API_VERSION"] = "2024-06-01"
    from igm_shared.config import get_settings

    get_settings.cache_clear()


class TestSupervisorHealthz:
    """Supervisor /healthz should return status."""

    def test_healthz(self) -> None:
        """GET /healthz should return ok."""
        from agents.supervisor.app import app

        with TestClient(app) as client:
            resp = client.get("/healthz")

        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert resp.json()["agent"] == "supervisor"


class TestSupervisorA2ATasks:
    """Supervisor /a2a/tasks should route and aggregate."""

    @pytest.fixture(autouse=True)
    def _mock_deps(self) -> None:
        """Mock auth, content safety, rate limiter, AOAI, and orchestrator.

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
            patch("agents.supervisor.app.AoaiClient"),
            patch("agents.supervisor.app.WorkflowOrchestrator"),
        ]
        self._mocks = [p.start() for p in self._patchers]

        # Mock content safety (approve both input and output)
        self._mocks[0].return_value = ModerationResult(
            approved=True, severity=ModerationSeverity.SAFE, reason="", categories=[]
        )

        # Mock AOAI client for routing and aggregation
        self._mock_aoai = MagicMock()
        self._mock_aoai.chat = AsyncMock()
        self._mocks[1].return_value = self._mock_aoai

        # Mock orchestrator
        self._mock_orchestrator = MagicMock()
        self._mock_orchestrator.fan_out = AsyncMock()
        self._mocks[2].return_value = self._mock_orchestrator

        yield
        for p in self._patchers:
            p.stop()

    def _apply_overrides(self, app: object) -> None:
        """Apply dependency overrides to the given app instance."""
        app.dependency_overrides[self._validate_token] = self._override_validate_token
        app.dependency_overrides[self._check_rate_limit] = self._override_check_rate_limit

    def test_a2a_tasks_returns_aggregated_answer(self) -> None:
        """POST /a2a/tasks should route, fan out, and aggregate."""
        # Routing LLM returns "hr, research"
        self._mock_aoai.chat.side_effect = [
            "hr, research",  # Routing decision
            "Aggregated answer from both specialists.",  # Aggregation
        ]

        # Orchestrator returns results from both specialists
        self._mock_orchestrator.fan_out.return_value = {
            "results": {
                "hr": "PTO policy is 20 days.",
                "research": "Industry average is 15 days.",
            },
            "errors": {},
            "session_id": "session-123",
        }

        from agents.supervisor.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/a2a/tasks",
                json={
                    "message": {"role": "user", "content": "What is the PTO policy?"},
                    "task_id": "task-123",
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "completed"
        assert data["content"] == "Aggregated answer from both specialists."

        # Verify routing was called
        routing_call = self._mock_aoai.chat.call_args_list[0]

        # chat(messages, **kwargs) - messages is the first positional arg
        messages = routing_call[0][0]
        # System message should contain routing instructions
        assert "hr" in messages[0]["content"].lower()
        # User message should contain the original prompt
        assert "pto" in messages[1]["content"].lower()

        # Verify fan_out was called with correct targets
        self._mock_orchestrator.fan_out.assert_called_once()
        fan_out_kwargs = self._mock_orchestrator.fan_out.call_args[1]
        assert fan_out_kwargs["targets"] == ["hr", "research"]
        assert fan_out_kwargs["caller_oid"] == "test-oid"

        # Routing and aggregation call /openai as the supervisor's own identity
        # (Agent app role), never with the user's token.
        for call in self._mocks[1].call_args_list:
            assert call.kwargs == {"managed_identity": True}

    def test_a2a_tasks_defaults_to_hr_on_routing_failure(self) -> None:
        """When routing LLM fails, should default to HR specialist."""
        # Routing LLM raises an exception
        self._mock_aoai.chat.side_effect = [
            Exception("LLM unavailable"),  # Routing fails
            "Fallback answer from HR.",  # Aggregation
        ]

        self._mock_orchestrator.fan_out.return_value = {
            "results": {"hr": "HR policy answer."},
            "errors": {},
            "session_id": "session-456",
        }

        from agents.supervisor.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/a2a/tasks",
                json={
                    "message": {"role": "user", "content": "What is PTO?"},
                    "task_id": "task-456",
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        # Should have defaulted to HR only
        self._mock_orchestrator.fan_out.assert_called_once()
        assert self._mock_orchestrator.fan_out.call_args[1]["targets"] == ["hr"]

    def test_a2a_tasks_handles_no_results(self) -> None:
        """When no specialists return results, should return a fallback message."""
        self._mock_aoai.chat.side_effect = [
            "hr",  # Routing
        ]

        self._mock_orchestrator.fan_out.return_value = {
            "results": {},
            "errors": {"hr": "Specialist unavailable"},
            "session_id": "session-789",
        }

        from agents.supervisor.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/a2a/tasks",
                json={
                    "message": {"role": "user", "content": "Test"},
                    "task_id": "task-789",
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert "issue while processing" in data["content"]

    def test_a2a_tasks_returns_raw_answers_on_aggregation_failure(self) -> None:
        """When aggregation LLM fails, should return raw specialist answers."""
        self._mock_aoai.chat.side_effect = [
            "hr",  # Routing
            Exception("Aggregation failed"),  # Aggregation fails
        ]

        self._mock_orchestrator.fan_out.return_value = {
            "results": {"hr": "PTO policy is 20 days."},
            "errors": {},
            "session_id": "session-abc",
        }

        from agents.supervisor.app import app

        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/a2a/tasks",
                json={
                    "message": {"role": "user", "content": "What is PTO?"},
                    "task_id": "task-abc",
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        # Should contain the raw HR answer
        assert "PTO policy is 20 days" in data["content"]
        data = resp.json()
        # Should contain the raw HR answer
        assert "PTO policy is 20 days" in data["content"]
