"""Conversation-turn identity for the Unified Audit Envelope (see backend/audit_envelope/).

A turn is one user prompt and its answer. The entry agent (the supervisor,
behind APIM) starts the turn with start_turn(): it binds `conversation_id` and
`turn_id` as OpenTelemetry baggage, and the default propagators carry baggage
next to the W3C trace context over HTTP (httpx/FastAPI instrumentation) and
Service Bus (message_bus inject/extract). Every service therefore sees the same
IDs, and:

  - TurnSpanProcessor stamps them on every span (AppRequests/AppDependencies
    Properties "turn.id", "conversation.id").
  - TurnLogFilter stamps them on every log record (AppTraces Properties
    "turn_id", "conversation_id") and in the console format, so
    ContainerAppConsoleLogs_CL lines carry `turn=<id> trace=<id>`.
  - start_turn() logs `event_category="turn"` records (turn_started,
    turn_completed with outcome and duration): the curator in
    backend/audit_envelope/curator builds one envelope per turn_completed.

Metrics are not stamped: a turn ID would be an unbounded metric dimension.
Per-turn token counts and durations come from the spans instead.

IDs come from the X-Turn-Id / X-Conversation-Id headers, which APIM validates
(and generates for X-Turn-Id). They are correlation IDs, not identity: the
caller is always the one in the validated token.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from opentelemetry import baggage, context, trace
from opentelemetry.context import Context
from opentelemetry.sdk.trace import Span, SpanProcessor

TURN_ID_HEADER = "X-Turn-Id"
CONVERSATION_ID_HEADER = "X-Conversation-Id"

_TURN_KEY = "stss.turn_id"
_CONVERSATION_KEY = "stss.conversation_id"
# Same rule as the APIM agent policy: UUIDs and other short opaque IDs.
_ID_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,64}")

turn_logger = logging.getLogger("stss.turn")


def valid_id(value: str | None) -> str:
    """The ID if it is a well-formed correlation ID, else ""."""
    return value if value and _ID_PATTERN.fullmatch(value) else ""


def current_turn(ctx: Context | None = None) -> tuple[str, str]:
    """(conversation_id, turn_id) bound in the context, "" when absent."""
    return (
        str(baggage.get_baggage(_CONVERSATION_KEY, ctx) or ""),
        str(baggage.get_baggage(_TURN_KEY, ctx) or ""),
    )


@contextmanager
def bind_turn(conversation_id: str, turn_id: str) -> Iterator[None]:
    """Bind the turn's IDs as baggage, and on the current span, for the block."""
    ctx = baggage.set_baggage(_TURN_KEY, turn_id)
    if conversation_id:
        ctx = baggage.set_baggage(_CONVERSATION_KEY, conversation_id, context=ctx)
    # The server span started before the IDs were known.
    span = trace.get_current_span()
    if span.is_recording():
        span.set_attributes(_span_attributes(conversation_id, turn_id))
    token = context.attach(ctx)
    try:
        yield
    finally:
        context.detach(token)


@contextmanager
def attached(ctx: Context) -> Iterator[None]:
    """Make `ctx` (e.g. extracted from a Service Bus message) current for the block.

    start_as_current_span(context=...) only parents the span; its baggage would
    not reach child spans and logs.
    """
    token = context.attach(ctx)
    try:
        yield
    finally:
        context.detach(token)


def _span_attributes(conversation_id: str, turn_id: str) -> dict[str, str]:
    attrs = {"turn.id": turn_id}
    if conversation_id:
        attrs["conversation.id"] = conversation_id
    return attrs


class TurnSpanProcessor(SpanProcessor):
    """Copy the turn's IDs from baggage onto every span when it starts."""

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        conversation_id, turn_id = current_turn(parent_context)
        if turn_id:
            span.set_attributes(_span_attributes(conversation_id, turn_id))


class TurnLogFilter(logging.Filter):
    """Add turn_id, conversation_id and trace_id to log records in a turn.

    Records outside a turn get no attributes; the console formatter defaults them.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        conversation_id, turn_id = current_turn()
        if turn_id:
            record.turn_id = turn_id
            if conversation_id:
                record.conversation_id = conversation_id
        span_context = trace.get_current_span().get_span_context()
        if span_context.is_valid and not hasattr(record, "trace_id"):
            record.trace_id = format(span_context.trace_id, "032x")
        return True


@dataclass
class Turn:
    """The turn being served. The entry agent sets `outcome` before it ends."""

    conversation_id: str
    turn_id: str
    # completed | blocked_input | censored_output | killed (kill switch) | error
    outcome: str = "completed"
    # False for an internal call inside a turn another agent started.
    entry: bool = True
    # True once the request was queued: the worker that finishes the turn logs
    # turn_completed (record_turn_completed), not start_turn.
    deferred: bool = False


@contextmanager
def start_turn(conversation_id: str | None, turn_id: str | None, **fields: Any) -> Iterator[Turn]:
    """Start a turn (or join the one already bound) and log its start and end.

    `fields` (caller_oid, client_ip, agent, task_id, ...) go on both turn
    records. Never pass tokens or unredacted user text.
    """
    bound_conversation, bound_turn = current_turn()
    if bound_turn:
        # Inside a turn already: the agent that started it owns its records.
        yield Turn(bound_conversation, bound_turn, entry=False)
        return

    turn = Turn(valid_id(conversation_id), valid_id(turn_id) or str(uuid.uuid4()))
    started = time.perf_counter()
    with bind_turn(turn.conversation_id, turn.turn_id):
        _turn_record("turn_started", turn, fields)
        try:
            yield turn
        except Exception:
            if turn.outcome == "completed":
                turn.outcome = "error"
            raise
        finally:
            if not turn.deferred:
                _turn_record(
                    "turn_completed",
                    turn,
                    {
                        **fields,
                        "outcome": turn.outcome,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    },
                )


def record_turn_completed(
    conversation_id: str, turn_id: str, outcome: str, duration_ms: float, **fields: Any
) -> None:
    """Log turn_completed for a deferred turn (one whose work was queued).

    Called by the worker that finished the turn, possibly on another replica.
    Same rule as start_turn: never pass tokens or unredacted user text.
    """
    turn = Turn(valid_id(conversation_id), valid_id(turn_id), outcome=outcome)
    if not turn.turn_id:
        return
    _turn_record(
        "turn_completed",
        turn,
        {**fields, "outcome": outcome, "duration_ms": round(duration_ms, 1)},
    )


def _turn_record(event_type: str, turn: Turn, fields: dict[str, Any]) -> None:
    turn_logger.info(
        "Turn %s %s",
        turn.turn_id,
        event_type.removeprefix("turn_"),
        extra={
            "event_category": "turn",
            "event_type": event_type,
            "turn_id": turn.turn_id,
            "conversation_id": turn.conversation_id,
            **{key: str(value) for key, value in fields.items()},
        },
    )
