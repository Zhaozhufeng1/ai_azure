"""Emit-time correlation: turn IDs on spans, logs and across the Service Bus hop."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from stss_shared.turn_context import (
    TurnLogFilter,
    TurnSpanProcessor,
    attached,
    bind_turn,
    current_turn,
    start_turn,
    valid_id,
)
from opentelemetry.propagate import extract, inject
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> tuple[object, InMemorySpanExporter]:
    """A private tracer with the turn processor, exporting to memory."""
    # The SDK hands out no-op tracers while OTEL_SDK_DISABLED is set.
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(TurnSpanProcessor())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider.get_tracer("test"), exporter


class TestValidId:
    @pytest.mark.parametrize("value", ["3f2a9c1e-0000-4000-8000-000000000001", "smoke-hr", "a.b:c"])
    def test_accepts_opaque_ids(self, value: str) -> None:
        assert valid_id(value) == value

    @pytest.mark.parametrize("value", [None, "", "x" * 65, "a b", "a;b", "<script>", "a\nb"])
    def test_rejects_malformed(self, value: str | None) -> None:
        assert valid_id(value) == ""


class TestSpans:
    def test_spans_in_a_turn_carry_its_ids(self, spans) -> None:
        tracer, exporter = spans
        with bind_turn("conv-1", "turn-1"), tracer.start_as_current_span("outer"):
            with tracer.start_as_current_span("inner"):
                pass
        attrs = {s.name: dict(s.attributes) for s in exporter.get_finished_spans()}
        assert attrs["outer"] == {"turn.id": "turn-1", "conversation.id": "conv-1"}
        assert attrs["inner"] == {"turn.id": "turn-1", "conversation.id": "conv-1"}

    def test_spans_outside_a_turn_are_untouched(self, spans) -> None:
        tracer, exporter = spans
        with tracer.start_as_current_span("alone"):
            pass
        assert dict(exporter.get_finished_spans()[0].attributes) == {}

    def test_ids_survive_the_service_bus_hop(self, spans) -> None:
        """Publisher injects into application properties; the worker extracts and attaches."""
        tracer, exporter = spans
        properties: dict[str, str] = {}
        with bind_turn("conv-1", "turn-1"), tracer.start_as_current_span("publish"):
            inject(properties)
        assert "baggage" in properties

        assert current_turn() == ("", "")
        with attached(extract(properties)), tracer.start_as_current_span("process"):
            assert current_turn() == ("conv-1", "turn-1")
            with tracer.start_as_current_span("child"):
                pass
        finished = {s.name: s for s in exporter.get_finished_spans()}
        assert finished["child"].attributes["turn.id"] == "turn-1"
        assert finished["process"].context.trace_id == finished["publish"].context.trace_id


class TestLogs:
    def _record(self) -> logging.LogRecord:
        record = logging.LogRecord("t", logging.INFO, __file__, 1, "msg", None, None)
        TurnLogFilter().filter(record)
        return record

    def test_records_in_a_turn_carry_its_ids(self, spans) -> None:
        tracer, _ = spans
        with bind_turn("conv-1", "turn-1"), tracer.start_as_current_span("s") as span:
            record = self._record()
            trace_id = format(span.get_span_context().trace_id, "032x")
        assert record.turn_id == "turn-1"
        assert record.conversation_id == "conv-1"
        assert record.trace_id == trace_id

    def test_records_outside_a_turn_get_nothing(self) -> None:
        record = self._record()
        assert not hasattr(record, "turn_id")
        assert not hasattr(record, "trace_id")

    def test_console_format_defaults_missing_ids(self) -> None:
        from stss_shared.telemetry import _CONSOLE_DEFAULTS, _CONSOLE_FORMAT

        formatter = logging.Formatter(_CONSOLE_FORMAT, defaults=_CONSOLE_DEFAULTS)
        assert formatter.format(self._record()) == "INFO t [turn=- trace=-]: msg"


class TestStartTurn:
    def _turn_records(self, caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
        return [r for r in caplog.records if getattr(r, "event_category", "") == "turn"]

    def test_logs_start_and_completion(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger="stss.turn")
        with start_turn("conv-1", "turn-1", agent="supervisor", caller_oid="oid-1") as turn:
            assert current_turn() == ("conv-1", "turn-1")
            turn.outcome = "censored_output"
        started, completed = self._turn_records(caplog)
        assert started.event_type == "turn_started"
        assert completed.event_type == "turn_completed"
        assert completed.outcome == "censored_output"
        assert completed.caller_oid == "oid-1"
        assert float(completed.duration_ms) >= 0
        assert current_turn() == ("", "")

    def test_generates_a_turn_id_for_a_malformed_one(self) -> None:
        with start_turn("bad id!", "also bad") as turn:
            assert turn.conversation_id == ""
            assert len(turn.turn_id) == 36

    def test_exception_marks_the_turn_failed(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger="stss.turn")
        with pytest.raises(RuntimeError), start_turn("c", "t"):
            raise RuntimeError("boom")
        assert self._turn_records(caplog)[-1].outcome == "error"

    def test_joins_an_existing_turn_without_records(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger="stss.turn")
        with bind_turn("conv-1", "turn-1"), start_turn("other", "other") as turn:
            assert (turn.conversation_id, turn.turn_id, turn.entry) == ("conv-1", "turn-1", False)
        assert self._turn_records(caplog) == []


class TestAgentAppTurns:
    """The entry agent starts the turn from APIM's headers and returns X-Turn-Id.

    The request is queued: POST logs turn_started, and the inbox worker that
    answers it logs turn_completed, inside the same turn (IDs ride the message).
    """

    @pytest.fixture
    def client(self, agent_env: None, inbox: object) -> TestClient:  # noqa: ARG002
        from stss_shared.a2a import AgentCard
        from stss_shared.agent_app import create_agent_app
        from stss_shared.auth import CallerContext, validate_token
        from stss_shared.content_safety import ModerationResult, ModerationSeverity
        from stss_shared.rate_limiter import check_rate_limit

        from tests.conftest import user_token

        self.inbox = inbox
        self.error: Exception | None = None  # raised by the worker's handler, set by a test

        async def caller() -> CallerContext:
            return CallerContext(
                subject="s", name="n", oid="oid-1", groups=[], raw_token=user_token("oid-1")
            )

        async def no_limit() -> None:
            return None

        app = create_agent_app(
            AgentCard(name="supervisor", description="d", url="/"), accept_tasks=True
        )
        app.dependency_overrides[validate_token] = caller
        app.dependency_overrides[check_rate_limit] = no_limit
        self.moderation = ModerationResult(
            approved=True, severity=ModerationSeverity.SAFE, reason="", categories=[]
        )
        with (
            patch("stss_shared.agent_app.moderate_text", new_callable=AsyncMock) as moderate,
            patch("stss_shared.task_intake.moderate_text", new_callable=AsyncMock) as out,
        ):
            moderate.return_value = self.moderation
            out.return_value = self.moderation
            self.moderate = moderate
            yield TestClient(app)

    async def _handler(self, task: object) -> dict:  # noqa: ARG002
        self.seen = current_turn()
        if self.error:
            raise self.error
        return {"content": "answer"}

    def _drain(self) -> None:
        import asyncio

        asyncio.run(self.inbox.drain(self._handler, agent="supervisor"))

    def _post(self, client: TestClient, **headers: str):
        return client.post(
            "/a2a/tasks",
            json={"message": {"role": "user", "content": "hi"}},
            headers={"Authorization": "Bearer t", **headers},
        )

    @staticmethod
    def _turn_records(caplog: pytest.LogCaptureFixture, event_type: str) -> list:
        return [r for r in caplog.records if getattr(r, "event_type", "") == event_type]

    def test_uses_the_gateway_headers(self, client: TestClient) -> None:
        resp = self._post(client, **{"X-Turn-Id": "turn-1", "X-Conversation-Id": "conv-1"})
        assert resp.status_code == 202
        assert resp.headers["X-Turn-Id"] == "turn-1"
        self._drain()
        # The worker runs inside the same turn: the IDs crossed the queue.
        assert self.seen == ("conv-1", "turn-1")

    def test_generates_a_turn_id_without_headers(self, client: TestClient) -> None:
        resp = self._post(client)
        assert len(resp.headers["X-Turn-Id"]) == 36

    def test_worker_completes_the_turn(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="stss.turn")
        resp = self._post(client, **{"X-Turn-Id": "turn-4", "X-Conversation-Id": "conv-4"})
        # Accepted, not finished: no turn_completed yet.
        assert [r.turn_id for r in self._turn_records(caplog, "turn_started")] == ["turn-4"]
        assert self._turn_records(caplog, "turn_completed") == []

        self._drain()
        [completed] = self._turn_records(caplog, "turn_completed")
        assert completed.turn_id == "turn-4"
        assert completed.conversation_id == "conv-4"
        assert completed.outcome == "completed"
        assert completed.caller_oid == "oid-1"
        assert completed.task_id == resp.json()["task_id"]
        assert float(completed.duration_ms) >= 0

    def test_worker_failure_is_an_error_turn(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="stss.turn")
        self.error = RuntimeError("boom")
        self._post(client, **{"X-Turn-Id": "turn-5"})
        self._drain()
        [completed] = self._turn_records(caplog, "turn_completed")
        assert completed.outcome == "error"

    def test_blocked_input_is_the_outcome(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        from stss_shared.content_safety import ModerationResult, ModerationSeverity

        caplog.set_level(logging.INFO, logger="stss.turn")
        self.moderate.return_value = ModerationResult(
            approved=False, severity=ModerationSeverity.HIGH, reason="no", categories=["Hate"]
        )
        resp = self._post(client, **{"X-Turn-Id": "turn-2"})
        assert resp.status_code == 400
        # FastAPI drops the injected Response on an HTTPException: the header
        # must ride on the exception.
        assert resp.headers["X-Turn-Id"] == "turn-2"
        completed = self._turn_records(caplog, "turn_completed")
        assert completed[-1].outcome == "blocked_input"
        assert completed[-1].turn_id == "turn-2"

    def test_queue_failure_carries_the_turn_id(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        from stss_shared.task_intake import IntakeError

        caplog.set_level(logging.INFO, logger="stss.turn")
        with patch(
            "stss_shared.agent_app.submit_task", AsyncMock(side_effect=IntakeError("bus down"))
        ):
            resp = self._post(client, **{"X-Turn-Id": "turn-3"})
        assert resp.status_code == 503
        assert resp.headers["X-Turn-Id"] == "turn-3"
        assert self._turn_records(caplog, "turn_completed")[-1].outcome == "error"
