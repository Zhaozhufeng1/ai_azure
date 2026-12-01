"""Kill switch + Unified Audit Envelope (backend/audit_envelope/) together.

A turn the kill switch refuses is recorded with outcome "killed", under the
turn ID the gateway sent, and every kill_switch_* event is stamped with that
turn (the envelope collects them in SecurityEvents), including across the
Service Bus hop to a specialist. Other outcomes are not mislabelled.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

REPO = Path(__file__).resolve().parents[3]
AUDIT_SCHEMA = REPO / "backend/audit_envelope/schema/envelope.schema.json"
AUDIT_KQL = REPO / "infra/modules/audit_envelope/kql/turn_envelopes.kql"

TURN_HEADERS = {"X-Turn-Id": "turn-0001", "X-Conversation-Id": "conv-0001"}


# ---------------------------------------------------------------------------
# Contract: what the envelope expects from the kill switch
# ---------------------------------------------------------------------------


class TestContract:
    def test_envelope_schema_has_killed_outcome(self) -> None:
        schema = json.loads(AUDIT_SCHEMA.read_text())
        outcome = schema["properties"]["Outcome"]
        assert "killed" in outcome["enum"]

    def test_envelope_collects_security_category_events(self) -> None:
        """kill_switch_* events are security events: the envelope's SecurityEvents picks them up."""
        assert 'Category == "security"' in AUDIT_KQL.read_text()

    @pytest.mark.asyncio
    async def test_kill_switch_events_are_security_category(self, kill, caplog) -> None:
        from stss_kill_switch import KillSwitchEngaged, enforce

        kill(("agent", "hr"))
        with caplog.at_level(logging.INFO, logger="stss.security"):
            with pytest.raises(KillSwitchEngaged):
                await enforce("test", agent="hr")
        types = {r.event_type: r.event_category for r in caplog.records}
        assert types == {"kill_switch_state_changed": "security", "kill_switch_blocked": "security"}


# ---------------------------------------------------------------------------
# Runtime: killed turns in the audit trail
# ---------------------------------------------------------------------------


@pytest.fixture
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


@pytest.fixture
def records(caplog: pytest.LogCaptureFixture):
    """Captured turn and security records, stamped by the audit envelope's log filter."""
    from stss_shared.turn_context import TurnLogFilter

    turn_filter = TurnLogFilter()
    caplog.handler.addFilter(turn_filter)
    caplog.set_level(logging.INFO)
    yield caplog
    caplog.handler.removeFilter(turn_filter)


def _events(records: pytest.LogCaptureFixture, event_type: str) -> list[logging.LogRecord]:
    # caplog.records is per test phase: read it when asserting, not in the fixture.
    return [r for r in records.records if getattr(r, "event_type", "") == event_type]


def _client(agent: str = "supervisor"):
    from fastapi.testclient import TestClient
    from stss_shared.a2a import AgentCard
    from stss_shared.agent_app import create_agent_app
    from stss_shared.auth import CallerContext, validate_token
    from stss_shared.rate_limiter import check_rate_limit

    from tests.conftest import user_token

    app = create_agent_app(AgentCard(name=agent, description="d", url="/"), accept_tasks=True)
    app.dependency_overrides[validate_token] = lambda: CallerContext(
        subject="u", name="User", oid="user-1", raw_token=user_token("user-1")
    )
    app.dependency_overrides[check_rate_limit] = lambda: None
    return TestClient(app)


def _task() -> dict:
    return {"message": {"role": "user", "content": "What is the PTO policy?"}}


@pytest.mark.usefixtures("_env")
class TestKilledTurns:
    @pytest.fixture(autouse=True)
    def _bus(self, _env, inbox) -> None:  # noqa: ARG002 (env first, then the bus)
        self.inbox = inbox

    def _ask(self, handler, headers: dict | None = None):
        from tests.conftest import post_and_answer

        return post_and_answer(_client(), self.inbox, handler, json=_task(), headers=headers)

    @pytest.mark.parametrize("kills", [[("agent", "supervisor")], [("global", "*")]])
    def test_refused_at_entry_is_a_killed_turn(self, kill, records, kills) -> None:
        kill(*kills, incident="INC0042")
        handler = AsyncMock(return_value={"content": "answer"})
        resp, _ = self._ask(handler, TURN_HEADERS)

        assert resp.status_code == 503
        handler.assert_not_awaited()
        [started] = _events(records, "turn_started")
        [completed] = _events(records, "turn_completed")
        assert started.turn_id == completed.turn_id == "turn-0001"
        assert completed.conversation_id == "conv-0001"
        assert completed.outcome == "killed"
        assert completed.caller_oid == "user-1"

    def test_killed_turn_returns_its_turn_id(self, kill) -> None:
        """The client and support can find the killed turn's envelope from the 503."""
        kill(("agent", "supervisor"))
        resp, _ = self._ask(AsyncMock(), TURN_HEADERS)
        assert resp.status_code == 503
        assert resp.headers.get("X-Turn-Id") == "turn-0001"

    def test_blocked_event_is_stamped_with_the_turn(self, kill, records) -> None:
        kill(("agent", "supervisor"), incident="INC0042")
        self._ask(AsyncMock(), TURN_HEADERS)

        [blocked] = _events(records, "kill_switch_blocked")
        assert blocked.turn_id == "turn-0001"
        assert blocked.conversation_id == "conv-0001"
        assert blocked.enforcement_point == "a2a_tasks"
        assert blocked.incident_id == "INC0042"

    def test_kill_mid_request_is_a_killed_turn(self, kill, records) -> None:
        """A kill hit by the inbox worker ends the same turn as killed."""
        kill(("model", "gpt-5-mini"))

        async def handler(task) -> dict:
            from stss_kill_switch import enforce

            await enforce("aoai_client", model="gpt-5-mini")
            return {"content": "unreachable"}

        resp, final = self._ask(handler, TURN_HEADERS)
        assert resp.status_code == 202
        assert final["status"] == "failed"
        [completed] = _events(records, "turn_completed")
        assert completed.turn_id == "turn-0001"
        assert completed.outcome == "killed"
        [blocked] = _events(records, "kill_switch_blocked")
        assert blocked.turn_id == "turn-0001"
        assert blocked.enforcement_point == "aoai_client"

    def test_turn_id_generated_when_the_gateway_sent_none(self, kill, records) -> None:
        kill(("agent", "supervisor"))
        self._ask(AsyncMock())
        [completed] = _events(records, "turn_completed")
        [blocked] = _events(records, "kill_switch_blocked")
        assert completed.outcome == "killed"
        assert completed.turn_id and blocked.turn_id == completed.turn_id

    def test_open_scope_turn_completes(self, kill, records, monkeypatch) -> None:
        from stss_shared.content_safety import ModerationResult

        monkeypatch.setattr(
            "stss_shared.task_intake.moderate_text",
            AsyncMock(return_value=ModerationResult(approved=True)),
        )
        kill(("agent", "hr"))  # another agent
        resp, final = self._ask(AsyncMock(return_value={"content": "answer"}), TURN_HEADERS)
        assert resp.status_code == 202
        assert final["status"] == "completed"
        [completed] = _events(records, "turn_completed")
        assert completed.outcome == "completed"
        assert not _events(records, "kill_switch_blocked")

    def test_content_safety_block_not_reported_as_killed(self, kill, records, monkeypatch) -> None:
        from stss_shared.content_safety import ModerationResult, ModerationSeverity

        kill(("agent", "hr"))
        blocked = ModerationResult(
            approved=False, severity=ModerationSeverity.HIGH, categories=["Hate"], reason="no"
        )
        monkeypatch.setattr("stss_shared.agent_app.moderate_text", AsyncMock(return_value=blocked))
        resp, _ = self._ask(AsyncMock(), TURN_HEADERS)
        assert resp.status_code == 400
        [completed] = _events(records, "turn_completed")
        assert completed.outcome == "blocked_input"

    def test_unexpected_error_not_reported_as_killed(self, kill, records) -> None:
        kill(("agent", "hr"))
        resp, final = self._ask(AsyncMock(side_effect=RuntimeError("boom")), TURN_HEADERS)
        assert resp.status_code == 202
        assert final["status"] == "failed"
        [completed] = _events(records, "turn_completed")
        assert completed.outcome == "error"


@pytest.mark.usefixtures("_env")
class TestKilledDelegations:
    @pytest.mark.asyncio
    async def test_fan_out_blocks_are_stamped_with_the_turn(self, kill, records, monkeypatch):
        from stss_shared.config import get_settings
        from stss_shared.message_bus import WorkflowOrchestrator
        from stss_shared.turn_context import bind_turn

        monkeypatch.setenv("SERVICE_BUS_CONNECTION_STRING", "Endpoint=sb://x/")
        get_settings.cache_clear()
        kill(("agent", "hr"), ("route", "supervisor:research"))
        with bind_turn("conv-0001", "turn-0001"):
            outcome = await WorkflowOrchestrator().fan_out("q", ["hr", "research"], "user-1", [])

        assert set(outcome["errors"]) == {"hr", "research"}
        blocked = _events(records, "kill_switch_blocked")
        assert {r.target for r in blocked} == {"hr", "supervisor:research"}
        assert {r.turn_id for r in blocked} == {"turn-0001"}

    @pytest.mark.asyncio
    async def test_specialist_block_carries_the_turn_over_service_bus(self, kill, records):
        """The turn travels as message baggage; the specialist's refusal joins its envelope."""
        from stss_shared.message_bus import AgentWorker, TaskMessage
        from stss_shared.turn_context import bind_turn
        from opentelemetry.propagate import inject

        kill(("agent", "hr"))
        properties: dict[str, str] = {}
        with bind_turn("conv-0001", "turn-0001"):
            inject(properties)

        worker = AgentWorker("hr", AsyncMock())
        worker._reply = AsyncMock()
        session = MagicMock()
        session.session = MagicMock(session_id="s1")
        sb_msg = MagicMock(enqueued_time_utc=datetime.now(UTC), application_properties=properties)
        task = TaskMessage("t1", "s1", "supervisor", "hr", "request", {"prompt": "q"})
        await worker._process(AsyncMock(), session, sb_msg, task)

        [blocked] = _events(records, "kill_switch_blocked")
        assert blocked.turn_id == "turn-0001"
        assert blocked.conversation_id == "conv-0001"
        assert blocked.enforcement_point == "agent_worker"
        assert "agent:hr" in worker._reply.await_args.args[2]["error"]
        # Only the entry agent writes turn records.
        assert not _events(records, "turn_completed")
