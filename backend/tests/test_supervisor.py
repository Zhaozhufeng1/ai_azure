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
    """POST /a2a/tasks queues; the inbox worker routes, fans out and aggregates."""

    @pytest.fixture(autouse=True)
    def _mock_deps(self, inbox: object) -> None:
        """Mock auth, content safety, rate limiter, AOAI and the orchestrator.

        Service Bus is the conftest FakeInbox: drain() runs the supervisor's
        real handler in a real InboxWorker.
        """
        from igm_shared.auth import CallerContext, validate_token
        from igm_shared.rate_limiter import check_rate_limit

        from tests.conftest import user_token

        self._inbox = inbox
        caller = CallerContext(
            subject="test-oid",
            name="Test User",
            oid="test-oid",
            groups=["HR"],
            raw_token=user_token("test-oid", ["HR"]),
        )

        async def _override_validate_token() -> CallerContext:
            return caller

        async def _override_check_rate_limit() -> None:
            return None

        self._overrides = {
            validate_token: _override_validate_token,
            check_rate_limit: _override_check_rate_limit,
        }
        safe = ModerationResult(
            approved=True, severity=ModerationSeverity.SAFE, reason="", categories=[]
        )
        self._patchers = [
            patch("igm_shared.agent_app.moderate_text", AsyncMock(return_value=safe)),
            patch("igm_shared.task_intake.moderate_text", AsyncMock(return_value=safe)),
            patch("agents.supervisor.app.AoaiClient"),
            patch("agents.supervisor.app.WorkflowOrchestrator"),
        ]
        self._mocks = [p.start() for p in self._patchers]
        self._aoai_cls = self._mocks[2]

        self._mock_aoai = MagicMock()
        self._mock_aoai.chat = AsyncMock()
        self._aoai_cls.return_value = self._mock_aoai

        self._mock_orchestrator = MagicMock()
        self._mock_orchestrator.fan_out = AsyncMock()
        self._mocks[3].return_value = self._mock_orchestrator

        yield
        for p in self._patchers:
            p.stop()

    def _ask(self, content: str = "Test") -> dict:
        """POST the prompt (202), let the inbox worker answer, return the final task."""
        from agents.supervisor.app import app, handle_inbox_task

        from tests.conftest import post_and_answer

        app.dependency_overrides.update(self._overrides)
        with TestClient(app) as client:
            resp, final = post_and_answer(
                client,
                self._inbox,
                handle_inbox_task,
                json={"message": {"role": "user", "content": content}},
                headers={"Authorization": "Bearer test-token"},
            )
        assert resp.status_code == 202
        assert resp.json()["status"] == "submitted"
        return final

    def test_a2a_tasks_returns_aggregated_answer(self) -> None:
        """Route, fan out over Service Bus and aggregate."""
        self._mock_aoai.chat.side_effect = [
            "hr, research",  # Routing decision
            "Aggregated answer from both specialists.",  # Aggregation
        ]
        self._mock_orchestrator.fan_out.return_value = {
            "results": {
                "hr": "PTO policy is 20 days.",
                "research": "Industry average is 15 days.",
            },
            "errors": {},
            "session_id": "session-123",
        }

        data = self._ask("What is the PTO policy?")

        assert data["status"] == "completed"
        assert data["content"] == "Aggregated answer from both specialists."

        messages = self._mock_aoai.chat.call_args_list[0][0][0]
        assert "hr" in messages[0]["content"].lower()
        assert "pto" in messages[1]["content"].lower()

        self._mock_orchestrator.fan_out.assert_called_once()
        fan_out_kwargs = self._mock_orchestrator.fan_out.call_args[1]
        assert fan_out_kwargs["targets"] == ["hr", "research"]
        # Identity and MCP token come from the verified, unsealed task token.
        assert fan_out_kwargs["caller_oid"] == "test-oid"
        assert fan_out_kwargs["caller_groups"] == ["HR"]
        assert fan_out_kwargs["mcp_token"]
        assert "bearer_token" not in fan_out_kwargs

        # Routing and aggregation call /openai as the supervisor's own identity
        # (Agent app role), never with the user's token.
        for call in self._aoai_cls.call_args_list:
            assert call.kwargs == {"managed_identity": True}

    def test_inbox_task_returns_each_specialists_reply(self) -> None:
        """For the history: each reply separately, with the groups it reported."""
        import asyncio

        from agents.supervisor.app import handle_inbox_task
        from igm_shared.message_bus import TaskMessage

        self._mock_aoai.chat.side_effect = ["hr, research", "Combined."]
        self._mock_orchestrator.fan_out.return_value = {
            "results": {"hr": "Bands are ...", "research": "Market is ..."},
            "errors": {},
            "document_groups": {"hr": ["grp-hr-admins"], "research": []},
            "session_id": "s",
        }
        task = TaskMessage(
            task_id="t",
            session_id="s",
            source="apim",
            target="supervisor",
            message_type="request",
            payload={"prompt": "Bands vs market?"},
        )

        result = asyncio.run(handle_inbox_task(task))

        assert result["content"] == "Combined."
        assert result["agent_replies"] == [
            {
                "agent": "hr",
                "question": "Bands vs market?",
                "question_labels": {
                    "source_agent": "user",
                    "document_groups": [],
                    "sensitivity": "general",
                },
                "content": "Bands are ...",
                "document_groups": ["grp-hr-admins"],
            },
            {
                "agent": "research",
                "question": "Bands vs market?",
                "question_labels": {
                    "source_agent": "user",
                    "document_groups": [],
                    "sensitivity": "general",
                },
                "content": "Market is ...",
                "document_groups": [],
            },
        ]
        # No conversation: no context, so each specialist got the message as is.
        assert result["context_labels"]["sensitivity"] == "general"

    def test_unreported_groups_stay_unknown(self) -> None:
        """A specialist that reported no groups is passed on as None (fail closed)."""
        import asyncio

        from agents.supervisor.app import handle_inbox_task
        from igm_shared.message_bus import TaskMessage

        self._mock_aoai.chat.side_effect = ["hr", "Combined."]
        self._mock_orchestrator.fan_out.return_value = {
            "results": {"hr": "Answer"},
            "errors": {},
            "session_id": "s",
        }
        task = TaskMessage(
            task_id="t",
            session_id="s",
            source="apim",
            target="supervisor",
            message_type="request",
            payload={"prompt": "Q"},
        )

        result = asyncio.run(handle_inbox_task(task))

        assert result["agent_replies"][0]["document_groups"] is None

    def test_a2a_tasks_defaults_to_hr_on_routing_failure(self) -> None:
        self._mock_aoai.chat.side_effect = [
            Exception("LLM unavailable"),  # Routing fails
            "Fallback answer from HR.",  # Aggregation
        ]
        self._mock_orchestrator.fan_out.return_value = {
            "results": {"hr": "HR policy answer."},
            "errors": {},
            "session_id": "session-456",
        }

        assert self._ask("What is PTO?")["status"] == "completed"
        assert self._mock_orchestrator.fan_out.call_args[1]["targets"] == ["hr"]

    def test_a2a_tasks_handles_no_results(self) -> None:
        self._mock_aoai.chat.side_effect = ["hr"]
        self._mock_orchestrator.fan_out.return_value = {
            "results": {},
            "errors": {"hr": "Specialist unavailable"},
            "session_id": "session-789",
        }

        assert "issue while processing" in self._ask()["content"]

    def test_a2a_tasks_returns_raw_answers_on_aggregation_failure(self) -> None:
        self._mock_aoai.chat.side_effect = ["hr", Exception("Aggregation failed")]
        self._mock_orchestrator.fan_out.return_value = {
            "results": {"hr": "PTO policy is 20 days."},
            "errors": {},
            "session_id": "session-abc",
        }

        assert "PTO policy is 20 days" in self._ask("What is PTO?")["content"]

    def test_a2a_tasks_reports_missing_access(self) -> None:
        """A user denied every needed specialist is told so, not "try again later"."""
        self._mock_aoai.chat.side_effect = ["research"]
        self._mock_orchestrator.fan_out.return_value = {
            "results": {},
            "errors": {"research": "Not authorized: Caller is not in a group allowed"},
            "denied": ["research"],
            "session_id": "s-1",
        }

        content = self._ask("Latest industry news?")["content"]

        assert "you lack permission or access to the research assistant" in content
        assert "try again later" not in content
        assert "group allowed" not in content

    def test_a2a_tasks_reports_access_and_other_failure(self) -> None:
        self._mock_aoai.chat.side_effect = ["hr, research"]
        self._mock_orchestrator.fan_out.return_value = {
            "results": {},
            "errors": {"hr": "Timed out", "research": "Not authorized: no group"},
            "denied": ["research"],
            "session_id": "s-2",
        }

        content = self._ask()["content"]

        assert "you lack permission or access to the research assistant" in content
        assert "try again later" in content

    def test_a2a_tasks_partial_denial_is_described_plainly(self) -> None:
        self._mock_aoai.chat.side_effect = ["hr, research", "Combined answer."]
        self._mock_orchestrator.fan_out.return_value = {
            "results": {"hr": "PTO is 20 days."},
            "errors": {"research": "Not authorized: Caller is not in a group allowed"},
            "denied": ["research"],
            "session_id": "s-3",
        }

        assert self._ask()["content"] == "Combined answer."

        aggregation_prompt = self._mock_aoai.chat.call_args_list[1][0][0][1]["content"]
        assert "does not have access to the research assistant" in aggregation_prompt
        assert "group allowed" not in aggregation_prompt
