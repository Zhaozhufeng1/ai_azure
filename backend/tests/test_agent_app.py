"""Tests for the shared agent app factory.

Agents serve /healthz and their Agent Card. Only the entry agent
(accept_tasks=True) takes user requests, asynchronously:
POST /a2a/tasks -> 202 + task ID (queued on Service Bus), the inbox worker
answers, GET /a2a/tasks/{id} returns the result. Service Bus is replaced by
the `inbox` fixture (conftest.FakeInbox), which drives a real InboxWorker.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from stss_shared.a2a import AgentCard, AgentSkill
from stss_shared.agent_app import create_agent_app
from stss_shared.content_safety import ModerationResult, ModerationSeverity

from tests.conftest import user_token

TEST_CARD = AgentCard(
    name="test-agent",
    description="A test agent.",
    url="/",
    skills=[AgentSkill(id="test", name="Test", description="Test skill.")],
)

SAFE = ModerationResult(approved=True, severity=ModerationSeverity.SAFE, reason="", categories=[])


@pytest.fixture(autouse=True)
def _setup_env(clean_env: None) -> None:  # noqa: ARG002
    """Set up minimal environment for agent app."""
    import os

    os.environ["AZURE_TENANT_ID"] = ""
    os.environ["AZURE_CLIENT_ID"] = ""
    from stss_shared.config import get_settings

    get_settings.cache_clear()


class TestAgentAppBasics:
    def test_healthz_returns_ok(self) -> None:
        with TestClient(create_agent_app(TEST_CARD)) as client:
            resp = client.get("/healthz")

        assert resp.status_code == 200
        assert resp.json() == {"status": "ok", "agent": "test-agent"}

    def test_agent_card(self) -> None:
        with TestClient(create_agent_app(TEST_CARD)) as client:
            resp = client.get("/.well-known/agent-card.json")

        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "test-agent"
        assert data["skills"][0]["id"] == "test"

    def test_no_http_task_endpoint_unless_accepting(self) -> None:
        """Specialists get work only from Service Bus: no /a2a/tasks routes."""
        with TestClient(create_agent_app(TEST_CARD)) as client:
            post = client.post("/a2a/tasks", json={"message": {"content": "hi"}})
            get = client.get("/a2a/tasks/some-id")

        assert post.status_code in (404, 405)
        assert get.status_code == 404


class TestAsyncTasks:
    """POST queues and returns 202; the inbox worker answers; GET reads the result."""

    @pytest.fixture(autouse=True)
    def _mock_deps(self) -> Any:
        from stss_shared.auth import CallerContext, validate_token
        from stss_shared.rate_limiter import check_rate_limit

        self.caller_oid = "test-oid"

        async def _caller() -> CallerContext:
            return CallerContext(
                subject=self.caller_oid,
                name="Test User",
                oid=self.caller_oid,
                groups=["HR"],
                raw_token=user_token(self.caller_oid, ["HR"]),
            )

        async def _no_limit() -> None:
            return None

        self._overrides = {validate_token: _caller, check_rate_limit: _no_limit}
        # Input moderation runs in agent_app, output moderation in the worker.
        with (
            patch("stss_shared.agent_app.moderate_text", new_callable=AsyncMock) as mod_in,
            patch("stss_shared.task_intake.moderate_text", new_callable=AsyncMock) as mod_out,
        ):
            mod_in.return_value = SAFE
            mod_out.return_value = SAFE
            self.moderate_input = mod_in
            self.moderate_output = mod_out
            yield

    def _client(self) -> TestClient:
        app = create_agent_app(TEST_CARD, accept_tasks=True)
        app.dependency_overrides.update(self._overrides)
        return TestClient(app)

    @staticmethod
    def _post(client: TestClient, content: str = "hello") -> Any:
        return client.post(
            "/a2a/tasks",
            json={"message": {"role": "user", "content": content}},
            headers={"Authorization": "Bearer test-token"},
        )

    def test_post_returns_202_and_queues(self, inbox: Any) -> None:
        with self._client() as client:
            resp = self._post(client)

        assert resp.status_code == 202
        data = resp.json()
        assert data["status"] == "submitted"
        assert data["content"] == ""
        assert resp.headers["Location"] == f"tasks/{data['task_id']}"
        assert resp.headers["Retry-After"]
        assert resp.headers["X-Turn-Id"]
        # Queued for this agent with a sealed (here: local-dev plain) token,
        # never the raw user token in the clear outside the sealed envelope.
        [task] = inbox.messages
        assert task.task_id == data["task_id"]
        assert task.target == "test-agent"
        assert task.message_type == "request"
        assert task.payload["prompt"] == "hello"
        assert set(task.payload["mcp_token"]) == {"plain"}

    def test_server_issues_the_task_id(self, inbox: Any) -> None:  # noqa: ARG002
        # Neither the client's turn_id nor a legacy task_id becomes the task ID.
        with self._client() as client:
            resp = client.post(
                "/a2a/tasks",
                json={
                    "turn_id": "client-turn",
                    "task_id": "client-chosen",
                    "message": {"content": "hello"},
                },
            )

        assert resp.status_code == 202
        assert resp.json()["task_id"] not in {"client-turn", "client-chosen"}

    def test_poll_until_completed(self, inbox: Any) -> None:
        async def handler(task: Any) -> dict:
            return {"content": f"Echo: {task.payload['prompt']}"}

        with self._client() as client:
            task_id = self._post(client).json()["task_id"]
            pending = client.get(f"/a2a/tasks/{task_id}")
            asyncio.run(inbox.drain(handler, agent="test-agent"))
            done = client.get(f"/a2a/tasks/{task_id}")

        assert pending.status_code == 200
        assert pending.json()["status"] == "submitted"
        assert pending.headers["Retry-After"]
        assert done.json() == {
            "task_id": task_id,
            "status": "completed",
            "content": "Echo: hello",
            "memories": [],
        }

    def test_worker_sees_the_verified_caller(self, inbox: Any) -> None:
        seen: dict[str, Any] = {}

        async def handler(task: Any) -> dict:
            seen.update(oid=task.caller_oid, groups=task.caller_groups, token=task.mcp_token)
            return {"content": "ok"}

        with self._client() as client:
            self._post(client)
            # A forged identity in the message body is replaced from the token.
            inbox.messages[0].caller_oid = "attacker"
            inbox.messages[0].caller_groups = ["Admins"]
            asyncio.run(inbox.drain(handler, agent="test-agent"))

        assert seen["oid"] == "test-oid"
        assert seen["groups"] == ["HR"]
        assert seen["token"]

    def test_other_callers_cannot_read_the_task(self, inbox: Any) -> None:
        async def handler(task: Any) -> dict:  # noqa: ARG001
            return {"content": "secret answer"}

        with self._client() as client:
            task_id = self._post(client).json()["task_id"]
            asyncio.run(inbox.drain(handler, agent="test-agent"))
            self.caller_oid = "someone-else"
            resp = client.get(f"/a2a/tasks/{task_id}")

        assert resp.status_code == 404

    def test_unknown_task_is_404(self) -> None:
        with self._client() as client:
            resp = client.get("/a2a/tasks/does-not-exist")

        assert resp.status_code == 404

    def test_rejects_moderated_input_without_queuing(
        self, inbox: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        self.moderate_input.return_value = ModerationResult(
            approved=False,
            severity=ModerationSeverity.HIGH,
            reason="Hate speech detected",
            categories=["hate"],
        )

        with caplog.at_level(logging.INFO), self._client() as client:
            resp = self._post(client, "bad content, mail me at a@b.com")

        assert resp.status_code == 400
        assert resp.json()["detail"]["error"] == "content_safety"
        assert resp.headers["X-Turn-Id"]
        assert inbox.messages == []
        blocked = [r for r in caplog.records if getattr(r, "event_type", "") == "content_blocked"]
        assert len(blocked) == 1
        assert blocked[0].direction == "input"
        assert "a@b.com" not in blocked[0].text_redacted
        prompts = [r for r in caplog.records if hasattr(r, "prompt_redacted")]
        assert prompts and "[EMAIL]" in prompts[0].prompt_redacted

    def test_censors_the_answer(self, inbox: Any, caplog: pytest.LogCaptureFixture) -> None:
        self.moderate_output.return_value = ModerationResult(
            approved=False,
            severity=ModerationSeverity.HIGH,
            reason="Violent content",
            categories=["violence"],
        )

        async def handler(task: Any) -> dict:  # noqa: ARG001
            return {"content": "some violent response"}

        with caplog.at_level(logging.INFO), self._client() as client:
            task_id = self._post(client).json()["task_id"]
            asyncio.run(inbox.drain(handler, agent="test-agent"))
            done = client.get(f"/a2a/tasks/{task_id}").json()

        assert done["status"] == "completed"
        assert "unable to provide a response" in done["content"]
        blocked = [r for r in caplog.records if getattr(r, "event_type", "") == "content_blocked"]
        assert [r.direction for r in blocked] == ["output"]

    def test_handler_failure_is_a_generic_failed_task(self, inbox: Any) -> None:
        async def handler(task: Any) -> dict:  # noqa: ARG001
            raise RuntimeError("internal detail: connection string xyz")

        with self._client() as client:
            task_id = self._post(client).json()["task_id"]
            asyncio.run(inbox.drain(handler, agent="test-agent"))
            done = client.get(f"/a2a/tasks/{task_id}").json()

        assert done["status"] == "failed"
        assert "xyz" not in done["content"]
        assert "try again" in done["content"]

    def test_stale_pending_task_is_reported_failed(self, inbox: Any) -> None:  # noqa: ARG002
        import stss_shared.task_store as store

        with self._client() as client:
            task_id = self._post(client).json()["task_id"]
            store._memory[task_id]["accepted_at"] = time.time() - 3600
            resp = client.get(f"/a2a/tasks/{task_id}")

        assert resp.json()["status"] == "failed"
        assert "too long" in resp.json()["content"]

    def test_503_when_the_task_cannot_be_queued(self) -> None:
        """No Service Bus configured: nothing is accepted, the user gets a 503."""
        with self._client() as client:
            resp = self._post(client)

        assert resp.status_code == 503
        assert resp.headers["X-Turn-Id"]
