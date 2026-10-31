"""Tests for the shared agent app factory (Phase 4.10).

Tests the create_agent_app() factory function with FastAPI TestClient,
verifying healthz, agent card, and A2A task endpoints with mocked
auth, content safety, and rate limiting dependencies.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from igm_shared.a2a import AgentCard, AgentSkill
from igm_shared.agent_app import create_agent_app
from igm_shared.content_safety import ModerationResult, ModerationSeverity

TEST_CARD = AgentCard(
    name="test-agent",
    description="A test agent.",
    url="/",
    skills=[AgentSkill(id="test", name="Test", description="Test skill.")],
)


@pytest.fixture(autouse=True)
def _setup_env(clean_env: None) -> None:  # noqa: ARG002
    """Set up minimal environment for agent app."""
    import os

    os.environ["AZURE_TENANT_ID"] = ""
    os.environ["AZURE_CLIENT_ID"] = ""
    from igm_shared.config import get_settings

    get_settings.cache_clear()


class TestAgentAppHealthz:
    """Agent app /healthz endpoint should return status."""

    def test_healthz_returns_ok(self) -> None:
        """GET /healthz should return status ok with agent name."""

        async def dummy_handler(request: object, caller: object) -> str:
            return "ok"

        app = create_agent_app(TEST_CARD, dummy_handler)

        with TestClient(app) as client:
            resp = client.get("/healthz")

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["agent"] == "test-agent"


class TestAgentAppAgentCard:
    """Agent app /.well-known/agent-card.json should return the card."""

    def test_agent_card(self) -> None:
        """GET /.well-known/agent-card.json should return the agent card."""

        async def dummy_handler(request: object, caller: object) -> str:
            return "ok"

        app = create_agent_app(TEST_CARD, dummy_handler)

        with TestClient(app) as client:
            resp = client.get("/.well-known/agent-card.json")

        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "test-agent"
        assert data["description"] == "A test agent."
        assert len(data["skills"]) == 1
        assert data["skills"][0]["id"] == "test"


class TestAgentAppA2ATasks:
    """Agent app /a2a/tasks endpoint should handle requests."""

    @pytest.fixture(autouse=True)
    def _mock_deps(self) -> None:
        """Mock auth, content safety, and rate limiter dependencies.

        Uses a hybrid approach:
        - ``app.dependency_overrides`` for ``validate_token`` and
          ``check_rate_limit`` (used via ``Depends()`` in route signatures)
          because ``unittest.mock.patch`` on the importing module breaks
          FastAPI's coroutine detection.
        - ``unittest.mock.patch`` for ``moderate_text`` (called directly in
          the handler body, not through ``Depends()``).
        """
        from igm_shared.auth import CallerContext, validate_token
        from igm_shared.rate_limiter import check_rate_limit

        # Build override functions once; they are applied per-app below.
        async def _override_validate_token() -> CallerContext:
            return CallerContext(
                subject="test-user",
                name="Test User",
                oid="test-oid",
                groups=["HR"],
                raw_token="test-token",
            )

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
        ]
        self._mocks = [p.start() for p in self._patchers]
        self._mock_moderate = self._mocks[0]
        self._mock_moderate.return_value = ModerationResult(
            approved=True, severity=ModerationSeverity.SAFE, reason="", categories=[]
        )

        yield
        for p in self._patchers:
            p.stop()

    def _apply_overrides(self, app: object) -> None:
        """Apply dependency overrides to the given app instance."""
        app.dependency_overrides[self._validate_token] = self._override_validate_token
        app.dependency_overrides[self._check_rate_limit] = self._override_check_rate_limit

    def test_a2a_tasks_returns_response(self) -> None:
        """POST /a2a/tasks should return a completed task response."""

        async def echo_handler(request: object, caller: object) -> str:
            return "Echo: hello"

        app = create_agent_app(TEST_CARD, echo_handler)
        self._apply_overrides(app)

        with TestClient(app) as client:
            resp = client.post(
                "/a2a/tasks",
                json={
                    "message": {"role": "user", "content": "hello"},
                    "task_id": "task-123",
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["task_id"] == "task-123"
        assert data["status"] == "completed"
        assert data["content"] == "Echo: hello"

    def test_a2a_tasks_rejects_moderated_input(self, caplog: pytest.LogCaptureFixture) -> None:
        """POST /a2a/tasks should reject content that fails moderation."""
        self._mock_moderate.return_value = ModerationResult(
            approved=False,
            severity=ModerationSeverity.HIGH,
            reason="Hate speech detected",
            categories=["hate"],
        )

        async def handler(request: object, caller: object) -> str:
            return "should not reach here"

        app = create_agent_app(TEST_CARD, handler)
        self._apply_overrides(app)

        with caplog.at_level(logging.INFO), TestClient(app) as client:
            resp = client.post(
                "/a2a/tasks",
                json={
                    "message": {"role": "user", "content": "bad content, mail me at a@b.com"},
                    "task_id": "task-456",
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 400
        data = resp.json()
        assert data["detail"]["error"] == "content_safety"

        # A security event for Sentinel, with the text redacted.
        blocked = [r for r in caplog.records if getattr(r, "event_type", "") == "content_blocked"]
        assert len(blocked) == 1
        assert blocked[0].direction == "input"
        assert blocked[0].categories == "hate"
        assert "a@b.com" not in blocked[0].text_redacted
        # The prompt is logged for the conversation, redacted too.
        prompts = [r for r in caplog.records if hasattr(r, "prompt_redacted")]
        assert prompts and "[EMAIL]" in prompts[0].prompt_redacted

    def test_a2a_tasks_censors_response(self, caplog: pytest.LogCaptureFixture) -> None:
        """POST /a2a/tasks should censor the response if it fails moderation."""
        # First call (input moderation) approves, second call (response moderation) rejects
        self._mock_moderate.side_effect = [
            ModerationResult(
                approved=True, severity=ModerationSeverity.SAFE, reason="", categories=[]
            ),
            ModerationResult(
                approved=False,
                severity=ModerationSeverity.HIGH,
                reason="Violent content",
                categories=["violence"],
            ),
        ]

        async def handler(request: object, caller: object) -> str:
            return "some violent response"

        app = create_agent_app(TEST_CARD, handler)
        self._apply_overrides(app)

        with caplog.at_level(logging.INFO), TestClient(app) as client:
            resp = client.post(
                "/a2a/tasks",
                json={
                    "message": {"role": "user", "content": "hello"},
                    "task_id": "task-789",
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert "unable to provide a response" in data["content"]
        blocked = [r for r in caplog.records if getattr(r, "event_type", "") == "content_blocked"]
        assert [r.direction for r in blocked] == ["output"]
