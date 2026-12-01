"""Each choke point in the services refuses killed work.

Choke points: agent_app /a2a/tasks, AoaiClient, McpClient, the supervisor's
fan-out, the specialists' Service Bus worker, and the MCP server's tools.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from stss_kill_switch import KillSwitchEngaged


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    from stss_shared.config import get_settings

    for name, value in {
        "AZURE_TENANT_ID": "",
        "APIM_BASE_URL": "http://test-apim:9000",
        "SERVICE_BUS_CONNECTION_STRING": "",
        "SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE": "",
        "CONTENT_SAFETY_ENDPOINT": "",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _caller():
    from stss_shared.auth import CallerContext

    from tests.conftest import user_token

    return CallerContext(
        subject="u", name="User", oid="user-1", groups=["g"], raw_token=user_token("user-1", ["g"])
    )


# ---------------------------------------------------------------------------
# agent_app POST /a2a/tasks (accept) and the inbox worker (answer)
# ---------------------------------------------------------------------------


def _agent_client(agent: str = "supervisor") -> TestClient:
    from stss_shared.a2a import AgentCard
    from stss_shared.agent_app import create_agent_app
    from stss_shared.auth import validate_token
    from stss_shared.rate_limiter import check_rate_limit

    app = create_agent_app(AgentCard(name=agent, description="d", url="/"), accept_tasks=True)
    app.dependency_overrides[validate_token] = _caller
    app.dependency_overrides[check_rate_limit] = lambda: None
    return TestClient(app)


def _task() -> dict:
    return {"message": {"role": "user", "content": "What is the PTO policy?"}}


class TestAgentApp:
    @pytest.fixture(autouse=True)
    def _bus(self, inbox) -> None:
        self.inbox = inbox

    def _ask(self, handler, agent: str = "supervisor", card: str | None = None):
        from tests.conftest import post_and_answer

        return post_and_answer(
            _agent_client(card or agent), self.inbox, handler, agent=agent, json=_task()
        )

    @pytest.mark.parametrize("kills", [[("agent", "supervisor")], [("global", "*")]])
    def test_killed_agent_returns_503_without_queuing(self, kill, kills) -> None:
        kill(*kills, incident="INC77")
        handler = AsyncMock(return_value={"content": "answer"})
        resp, _ = self._ask(handler)
        assert resp.status_code == 503
        assert resp.headers["X-STSS-Kill-Switch"] == "engaged"
        assert resp.json()["detail"]["incident_id"] == "INC77"
        assert self.inbox.messages == []
        handler.assert_not_awaited()

    def test_other_agent_killed_still_serves(self, kill) -> None:
        kill(("agent", "hr"))
        resp, final = self._ask(AsyncMock(return_value={"content": "answer"}))
        assert resp.status_code == 202
        assert final["status"] == "completed"
        assert final["content"] == "answer"

    def test_agent_role_overrides_card_name(self, kill, monkeypatch) -> None:
        from stss_kill_switch import get_kill_switch

        monkeypatch.setenv("AGENT_ROLE", "hr")
        get_kill_switch.cache_clear()
        kill(("agent", "hr"))
        resp, _ = self._ask(AsyncMock(), agent="hr", card="specialist-hr")
        assert resp.status_code == 503

    def test_kill_engaged_after_acceptance_stops_the_worker(self, kill) -> None:
        """Queued before the kill, picked up after it: refused by the worker."""
        import asyncio

        handler = AsyncMock(return_value={"content": "answer"})
        client = _agent_client()
        resp = client.post("/a2a/tasks", json=_task())
        assert resp.status_code == 202
        kill(("agent", "supervisor"))
        asyncio.run(self.inbox.drain(handler, agent="supervisor"))
        final = client.get(f"/a2a/tasks/{resp.json()['task_id']}").json()
        assert final["status"] == "failed"
        assert "temporarily unavailable" in final["content"]
        handler.assert_not_awaited()

    def test_kill_raised_mid_request_fails_the_task(self, kill) -> None:
        kill(("model", "gpt-5-mini"))

        async def handler(task) -> dict:
            from stss_kill_switch import enforce

            await enforce("aoai_client", model="gpt-5-mini")
            return {"content": "unreachable"}

        resp, final = self._ask(handler)
        assert resp.status_code == 202
        assert final["status"] == "failed"
        assert "temporarily unavailable" in final["content"]


# ---------------------------------------------------------------------------
# AoaiClient / McpClient
# ---------------------------------------------------------------------------


class TestClients:
    @pytest.mark.asyncio
    async def test_model_kill_stops_llm_call(self, kill) -> None:
        """Primary and fallback both killed: no model is called."""
        from stss_shared.aoai_client import AoaiClient

        kill(("model", "gpt-6-luna"), ("model", "gpt-5-mini"))
        with patch("httpx.AsyncClient") as http:
            with pytest.raises(KillSwitchEngaged, match="model:gpt-5-mini"):
                await AoaiClient().chat([{"role": "user", "content": "hi"}])
        http.assert_not_called()

    @pytest.mark.asyncio
    async def test_primary_model_kill_falls_back(self, kill) -> None:
        """Primary killed: the call goes to the approved paired model."""
        from unittest.mock import AsyncMock, MagicMock

        from stss_shared.aoai_client import AoaiClient

        kill(("model", "gpt-6-luna"))
        resp = MagicMock()
        resp.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
        post = AsyncMock(return_value=resp)
        with patch("httpx.AsyncClient") as http:
            http.return_value.__aenter__.return_value.post = post
            assert await AoaiClient().chat([{"role": "user", "content": "hi"}]) == "ok"
        post.assert_awaited_once()
        assert "/deployments/gpt-5-mini/" in post.call_args[0][0]

    @pytest.mark.asyncio
    async def test_agent_kill_does_not_fall_back(self, kill, monkeypatch) -> None:
        from stss_kill_switch import get_kill_switch
        from stss_shared.aoai_client import AoaiClient

        monkeypatch.setenv("AGENT_ROLE", "hr")
        get_kill_switch.cache_clear()
        kill(("agent", "hr"))
        with patch("httpx.AsyncClient") as http:
            with pytest.raises(KillSwitchEngaged, match="agent:hr"):
                await AoaiClient().chat([{"role": "user", "content": "hi"}])
        http.assert_not_called()

    @pytest.mark.asyncio
    async def test_agent_kill_stops_llm_call(self, kill, monkeypatch) -> None:
        from stss_kill_switch import get_kill_switch
        from stss_shared.aoai_client import AoaiClient

        monkeypatch.setenv("AGENT_ROLE", "research")
        get_kill_switch.cache_clear()
        kill(("agent", "research"))
        with pytest.raises(KillSwitchEngaged):
            await AoaiClient().embed("text")

    @pytest.mark.asyncio
    async def test_route_kill_stops_tool_call_for_that_agent_only(self, kill, monkeypatch) -> None:
        from stss_kill_switch import get_kill_switch
        from stss_shared.mcp_client import McpClient

        kill(("route", "hr:ai_search"))
        monkeypatch.setenv("AGENT_ROLE", "hr")
        get_kill_switch.cache_clear()
        with pytest.raises(KillSwitchEngaged, match="route:hr:ai_search"):
            await McpClient("http://mcp").call_tool("ai_search", {"query": "q"})

        monkeypatch.setenv("AGENT_ROLE", "research")
        get_kill_switch.cache_clear()
        response = MagicMock(json=MagicMock(return_value={"results": []}))
        with patch("httpx.AsyncClient") as http:
            http.return_value.__aenter__.return_value.post = AsyncMock(return_value=response)
            assert await McpClient("http://mcp").call_tool("ai_search", {"query": "q"}) == {
                "results": []
            }


# ---------------------------------------------------------------------------
# Service Bus: supervisor fan-out and specialist worker
# ---------------------------------------------------------------------------


class TestMessageBus:
    @pytest.mark.asyncio
    async def test_fan_out_skips_killed_targets(self, kill, monkeypatch) -> None:
        from stss_shared.config import get_settings
        from stss_shared.message_bus import WorkflowOrchestrator

        monkeypatch.setenv("SERVICE_BUS_CONNECTION_STRING", "Endpoint=sb://x/")
        get_settings.cache_clear()
        kill(("agent", "hr"), ("route", "supervisor:research"))
        with patch("stss_shared.message_bus.MessageBusPublisher") as publisher:
            outcome = await WorkflowOrchestrator().fan_out("q", ["hr", "research"], "user-1", [])
        publisher.assert_not_called()
        assert outcome["results"] == {}
        assert "agent:hr" in outcome["errors"]["hr"]
        assert "route:supervisor:research" in outcome["errors"]["research"]

    @pytest.mark.asyncio
    async def test_worker_refuses_task_for_killed_agent(self, kill) -> None:
        from stss_shared.message_bus import AgentWorker, TaskMessage

        kill(("agent", "hr"))
        handler = AsyncMock(return_value={"content": "x"})
        worker = AgentWorker("hr", handler)
        worker._reply = AsyncMock()
        consumer = AsyncMock()
        session = MagicMock()
        session.session = MagicMock(session_id="s1")
        sb_msg = MagicMock(enqueued_time_utc=datetime.now(UTC), application_properties={})
        task = TaskMessage("t1", "s1", "supervisor", "hr", "request", {"prompt": "q"})
        with patch("stss_shared.message_bus.record_task") as record:
            await worker._process(consumer, session, sb_msg, task)
        handler.assert_not_awaited()
        assert "agent:hr" in worker._reply.await_args.args[2]["error"]
        consumer.complete_message.assert_awaited_once_with(sb_msg, session)
        consumer.dead_letter_message.assert_not_awaited()
        assert record.call_args.args[0] == "killed"

    @pytest.mark.asyncio
    async def test_worker_refuses_killed_route(self, kill) -> None:
        from stss_shared.message_bus import AgentWorker, TaskMessage

        kill(("route", "supervisor:research"))
        worker = AgentWorker("research", AsyncMock())
        worker._reply = AsyncMock()
        session = MagicMock()
        session.session = MagicMock(session_id="s1")
        sb_msg = MagicMock(enqueued_time_utc=datetime.now(UTC), application_properties={})
        task = TaskMessage("t1", "s1", "supervisor", "research", "request", {"prompt": "q"})
        await worker._process(AsyncMock(), session, sb_msg, task)
        assert "route:supervisor:research" in worker._reply.await_args.args[2]["error"]


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------


@pytest.fixture
def mcp_client() -> Callable[[], TestClient]:
    def make() -> TestClient:
        from stss_shared.auth import validate_user_token
        from stss_shared.rate_limiter import check_rate_limit
        from mcp_server.app import app

        app.dependency_overrides[validate_user_token] = _caller
        app.dependency_overrides[check_rate_limit] = lambda: None
        return TestClient(app)

    return make


class TestMcpServer:
    def test_tool_killed_for_every_caller(self, kill, mcp_client) -> None:
        kill(("route", "*:web_search"))
        with patch("mcp_server.tools.web_search.run", AsyncMock()) as run:
            resp = mcp_client().post(
                "/tools/call", json={"name": "web_search", "arguments": {"query": "q"}}
            )
        assert resp.status_code == 503
        run.assert_not_awaited()

    def test_other_tools_still_served(self, kill, mcp_client) -> None:
        kill(("route", "*:web_search"))
        with patch("mcp_server.tools.ai_search.run", AsyncMock(return_value={"results": []})):
            resp = mcp_client().post(
                "/tools/call", json={"name": "ai_search", "arguments": {"query": "q"}}
            )
        assert resp.status_code == 200

    def test_mcp_agent_killed(self, kill, mcp_client) -> None:
        kill(("agent", "mcp"))
        resp = mcp_client().post("/tools/call", json={"name": "ai_search", "arguments": {}})
        assert resp.status_code == 503

    @pytest.mark.asyncio
    async def test_web_search_model_killed(self, kill, monkeypatch) -> None:
        from stss_shared.config import get_settings
        from mcp_server.tools import web_search

        monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://foundry")
        monkeypatch.setenv("BING_CONNECTION_ID", "conn")
        monkeypatch.setenv("WEB_SEARCH_AGENT_MODEL", "gpt-4.1-mini")
        get_settings.cache_clear()
        kill(("model", "gpt-4.1-mini"))
        with patch.object(web_search, "AgentsClient") as agents:
            with pytest.raises(KillSwitchEngaged):
                await web_search.run({"query": "q"})
        agents.assert_not_called()
