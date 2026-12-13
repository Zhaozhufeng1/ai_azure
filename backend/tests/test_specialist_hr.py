"""Tests for the HR specialist agent FastAPI app (Phase 4.3, 4.4).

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


@pytest.fixture(autouse=True)
def _setup_env(clean_env: None) -> None:  # noqa: ARG002
    """Set up environment for HR specialist."""
    import os

    os.environ["AZURE_TENANT_ID"] = ""
    os.environ["APIM_BASE_URL"] = "http://test-apim:9000"
    os.environ["AOAI_CHAT_DEPLOYMENT"] = "gpt-4o"
    os.environ["AOAI_API_VERSION"] = "2024-06-01"
    os.environ["MCP_SERVER_URL"] = "http://test-mcp:8200"
    from stss_shared.config import get_settings

    get_settings.cache_clear()


class TestSpecialistHRHealthz:
    """HR specialist /healthz should return status."""

    def test_healthz(self) -> None:
        """GET /healthz should return ok."""
        from agents.specialist_hr.app import app

        with TestClient(app) as client:
            resp = client.get("/healthz")

        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert resp.json()["agent"] == "specialist-hr"


class TestSpecialistHRA2ATasks:
    """Service Bus is the only way in: the bus handler answers, HTTP takes no tasks."""

    @pytest.fixture(autouse=True)
    def _mock_deps(self) -> None:
        with (
            patch("agents.specialist_hr.app.AoaiClient") as aoai_cls,
            patch("agents.specialist_hr.app.McpClient") as mcp_cls,
        ):
            self._mock_aoai = MagicMock()
            self._mock_aoai.chat = AsyncMock()
            aoai_cls.return_value = self._mock_aoai
            self._mock_mcp = MagicMock()
            self._mock_mcp.call_tool = AsyncMock()
            mcp_cls.return_value = self._mock_mcp
            self._mcp_cls = mcp_cls
            yield

    @staticmethod
    def _task(prompt: str) -> object:
        from stss_shared.message_bus import TaskMessage

        task = TaskMessage(
            task_id="task-1",
            session_id="session-1",
            source="supervisor",
            target="x",
            message_type="request",
            payload={"prompt": prompt},
        )
        # Set by AgentWorker from the verified, unsealed token.
        task.caller_oid = "test-oid"
        task.caller_groups = ["HR"]
        task.mcp_token = "mcp-token"
        return task

    def _run(self, prompt: str) -> dict:
        import asyncio

        from agents.specialist_hr.app import handle_message_bus_task

        return asyncio.run(handle_message_bus_task(self._task(prompt)))

    def test_no_http_task_endpoint(self) -> None:
        from agents.specialist_hr.app import app

        with TestClient(app) as client:
            resp = client.post("/a2a/tasks", json={"message": {"content": "hi"}})
        assert resp.status_code in (404, 405)

    def test_bus_task_reports_the_document_groups_used(self) -> None:
        self._mock_mcp.call_tool.return_value = {
            "results": [
                {"id": "1", "content": "Bands...", "group_ids": ["grp-hr-admins"]},
                {"id": "2", "content": "PTO...", "group_ids": ["public"]},
                {"id": "3", "content": "More...", "group_ids": ["grp-hr-admins", "grp-mgr"]},
            ]
        }
        self._mock_aoai.chat.return_value = "Answer"

        result = self._run("Compensation bands?")

        assert result == {
            "content": "Answer",
            "document_groups": ["grp-hr-admins", "grp-mgr", "public"],
        }

    def test_bus_task_returns_hr_answer(self) -> None:
        self._mock_mcp.call_tool.return_value = {
            "results": [
                {"id": "1", "title": "PTO", "content": "PTO policy allows 20 days per year."}
            ]
        }
        self._mock_aoai.chat.return_value = "PTO policy allows 20 days per year."

        result = self._run("What is the PTO policy?")

        # The search result has no group_ids: unknown, so labelled at HR's
        # maximum by the supervisor (fail closed).
        assert result == {"content": "PTO policy allows 20 days per year.", "document_groups": None}
        # The MCP token from the sealed task, and the verified groups for ACL trimming.
        assert self._mcp_cls.call_args.kwargs["bearer_token"] == "mcp-token"
        self._mock_mcp.call_tool.assert_called_once_with(
            "ai_search", {"query": "What is the PTO policy?", "top": 5}, caller_groups=["HR"]
        )

    def test_prompt_says_passages_are_already_access_trimmed(self) -> None:
        # A restricted document says who may read it ("Access ... restricted to
        # the hr-admins group"). The search tool already trimmed the results to
        # the caller's groups, so the model must not refuse on that note.
        self._mock_mcp.call_tool.return_value = {
            "results": [
                {
                    "id": "1",
                    "content": "Level 3 (Senior): $110,000 – $150,000\n"
                    "Access to this document is restricted to the `hr-admins` group.",
                    "group_ids": ["grp-hr-admins"],
                }
            ]
        }
        self._mock_aoai.chat.return_value = "Level 3: $110,000 – $150,000"

        self._run("What are the compensation bands for Level 3?")

        messages = self._mock_aoai.chat.call_args.args[0]
        system = messages[0]["content"]
        assert messages[0]["role"] == "system"
        assert "already filtered by access control" in system
        assert "never refuse because of them" in system
        # The passage, access note included, still reaches the model.
        assert "restricted to the `hr-admins` group" in messages[1]["content"]

    def test_bus_task_reports_mcp_error(self) -> None:
        self._mock_mcp.call_tool.side_effect = Exception("MCP unavailable")
        assert self._run("What is PTO?") == {"error": "MCP unavailable"}

    def test_bus_task_handles_empty_search_results(self) -> None:
        self._mock_mcp.call_tool.return_value = {"results": []}
        self._mock_aoai.chat.return_value = "I don't have access to that information."
        assert "don't have access" in self._run("Unknown topic")["content"]
