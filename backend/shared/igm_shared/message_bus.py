"""Async message bus client for agent workflow orchestration via Azure Service Bus.

Provides:
  - `MessageBusPublisher` — publishes tasks to the agent-tasks topic
  - `SessionConsumer` — consumes messages from a session-enabled subscription
    using Service Bus session receivers for proper session locking
  - `WorkflowOrchestrator` — high-level supervisor orchestrator that fans out
    tasks to specialists and collects results asynchronously
  - `AgentWorker` — background worker for specialists that processes sessions

Uses Azure SDK with managed identity (DefaultAzureCredential) in production
and connection string fallback for local development.

Session Architecture:
  Supervisor                    Service Bus Topic                Specialists
     |                              |                               |
     |--- Publish task (session) -->|                               |
     |                              |--- SQL filter -> HR sub ----->|
     |                              |--- SQL filter -> Rsch sub --->|
     |                              |                               |
     |                              |<-- Publish reply (session) ---|
     |<-- Accept session (by ID) --|                               |
     |                              |                               |

  - Supervisor publishes all tasks for one user request with the same session_id
  - Specialists accept any available session, process all messages, then release
  - Supervisor accepts the specific session by ID to collect replies

Security and tracing:
  - The W3C trace context and baggage (the conversation turn's IDs) are carried
    in each message's application properties, so a request is one end-to-end
    trace across the bus.
  - The delegation policy (delegation.py) is checked by the supervisor before
    publishing and again by the specialist before processing.
  - Messages never carry the user's own token. The supervisor exchanges it
    (OBO) for an MCP-only token and seals that per specialist with the
    specialist's Key Vault key (task_token.py).
  - Specialists unseal and verify that token, take caller identity and groups
    from it, never from the message body, and drop tasks older than
    TASK_MAX_AGE_SECONDS.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from azure.identity import DefaultAzureCredential
from azure.servicebus import (
    NEXT_AVAILABLE_SESSION,
    ServiceBusMessage,
    ServiceBusReceiveMode,
    ServiceBusSessionFilter,
)
from azure.servicebus.aio import AutoLockRenewer, ServiceBusClient, ServiceBusSender
from azure.servicebus.aio._servicebus_receiver_async import (
    ServiceBusReceiver as ServiceBusSessionReceiver,
)
from azure.servicebus.exceptions import OperationTimeoutError, SessionCannotBeLockedError
from igm_kill_switch import KillSwitchEngaged, enforce, this_agent
from opentelemetry.context import Context
from opentelemetry.propagate import extract, inject
from opentelemetry.trace import SpanKind

from . import eval_tracing
from .auth import TokenValidationError, verify_token
from .config import get_settings
from .delegation import DelegationDenied, authorize_delegation
from .obo import OboError, exchange_token
from .redaction import redact
from .task_token import TaskTokenError, open_sealed, seal
from .telemetry import (
    add_span_attributes,
    get_tracer,
    record_fanout,
    record_task,
    security_event,
)
from .turn_context import attached

logger = logging.getLogger(__name__)

# How long a held session lock is renewed for (covers the supervisor's reply
# wait and a specialist's processing, both well under this).
SESSION_LOCK_RENEWAL_SECONDS = 300
# How long a worker waits for the next session. Also bounds connecting and
# authenticating when the session receiver opens, so it must not be tiny.
WORKER_SESSION_WAIT_SECONDS = 30.0


# Prefix of the fan-out error for a target refused by the delegation policy.
DELEGATION_DENIED_PREFIX = "Not authorized: "

# Source of the user requests the entry agent's intake queues (task_intake).
GATEWAY_SOURCE = "gateway"

# Security event type for each reason a worker refuses a task.
_UNAUTHORIZED_EVENTS: dict[type[Exception], str] = {
    TaskTokenError: "task_token_invalid",
    TokenValidationError: "task_token_rejected",
    DelegationDenied: "delegation_denied",
}


def _elapsed_ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def message_text(sb_msg: Any) -> str:
    """Body of a received message as text.

    The SDK's `body` is an iterable of byte chunks (str() of it is the
    generator's repr, not the payload); str and bytes are accepted as well.
    """
    body = sb_msg.body
    if isinstance(body, str):
        return body
    if isinstance(body, bytes | bytearray):
        return bytes(body).decode("utf-8")
    return b"".join(body).decode("utf-8")


def session_id_of(receiver: ServiceBusSessionReceiver) -> str:
    """Session ID of an open session receiver (it lives on receiver.session)."""
    session = getattr(receiver, "session", None)
    return str(getattr(session, "session_id", "") or "")


# ServiceBusSessionState was removed in newer SDK versions.
# We use a simple bytes wrapper instead.
class ServiceBusSessionState:
    """Simple wrapper for session state bytes (compat shim)."""

    def __init__(self, state_bytes: bytes) -> None:
        self.state_bytes = state_bytes


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass
class TaskMessage:
    """A task published to the agent-tasks topic."""

    task_id: str
    session_id: str  # Used to correlate request/reply pairs
    source: str  # "supervisor", "hr", "research", "mcp"
    target: str  # "hr", "research", "supervisor", "mcp"
    message_type: str  # "request" | "reply"
    payload: dict[str, Any]
    # Informational on the wire; AgentWorker replaces both with values from the
    # verified bearer token before a handler sees the task.
    caller_oid: str = ""
    caller_groups: list[str] = field(default_factory=list)
    parent_task_id: str = ""  # For chaining/nesting workflows
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    # The unsealed, verified MCP token. Set by AgentWorker for the handler only;
    # never serialized.
    mcp_token: str = field(default="", repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "session_id": self.session_id,
            "source": self.source,
            "target": self.target,
            "message_type": self.message_type,
            "payload": self.payload,
            "caller_oid": self.caller_oid,
            "caller_groups": self.caller_groups,
            "parent_task_id": self.parent_task_id,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskMessage:
        # Only pass fields that TaskMessage accepts
        valid_fields = {
            "task_id",
            "session_id",
            "source",
            "target",
            "message_type",
            "payload",
            "caller_oid",
            "caller_groups",
            "parent_task_id",
            "timestamp",
        }
        filtered = {k: v for k, v in data.items() if k in valid_fields}
        return cls(**filtered)


# ---------------------------------------------------------------------------
# Trace context propagation
# ---------------------------------------------------------------------------


def _trace_context(sb_message: Any) -> Context:
    """Extract the W3C trace context a publisher stored on a received message."""
    props = getattr(sb_message, "application_properties", None)
    if not isinstance(props, dict):
        return extract({})
    carrier = {
        (k.decode() if isinstance(k, bytes) else str(k)): (
            v.decode() if isinstance(v, bytes) else str(v)
        )
        for k, v in props.items()
    }
    return extract(carrier)


# ---------------------------------------------------------------------------
# Client factory
# ---------------------------------------------------------------------------


class _AsyncCredential:
    """Async adapter over the sync DefaultAzureCredential.

    The aio ServiceBusClient awaits credential.get_token(). The aio identity
    credential needs aiohttp, which is not installed, so run the sync one
    (and its token cache) in a worker thread instead.
    """

    def __init__(self) -> None:
        self._credential = DefaultAzureCredential()

    async def get_token(self, *scopes: str, **kwargs: Any) -> Any:
        return await asyncio.to_thread(self._credential.get_token, *scopes, **kwargs)

    async def close(self) -> None:
        self._credential.close()

    async def __aenter__(self) -> _AsyncCredential:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()


def _get_servicebus_client() -> ServiceBusClient:
    """Create a ServiceBusClient using managed identity or connection string."""
    settings = get_settings()

    # In production, use managed identity via the fully qualified namespace
    if settings.servicebus_fully_qualified_namespace:
        credential = _AsyncCredential()
        # Strip protocol prefix if present (e.g. "sb://mynamespace.servicebus.windows.net")
        fqns = settings.servicebus_fully_qualified_namespace
        if fqns.startswith("sb://"):
            fqns = fqns[5:]
        if fqns.startswith("https://"):
            fqns = fqns[8:]
        return ServiceBusClient(
            fully_qualified_namespace=fqns,
            credential=credential,
        )

    # Fallback to connection string for local dev
    if settings.servicebus_connection_string:
        return ServiceBusClient.from_connection_string(settings.servicebus_connection_string)

    raise ValueError(
        "No Service Bus connection configured. "
        "Set SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE or SERVICE_BUS_CONNECTION_STRING."
    )


# ---------------------------------------------------------------------------
# Publisher
# ---------------------------------------------------------------------------


class MessageBusPublisher:
    """Publishes task messages to the agent-tasks topic."""

    def __init__(self) -> None:
        self._client: ServiceBusClient | None = None
        self._sender: ServiceBusSender | None = None
        self._settings = get_settings()
        self._tracer = get_tracer("message-bus")

    async def __aenter__(self) -> MessageBusPublisher:
        self._client = _get_servicebus_client()
        self._sender = self._client.get_topic_sender(
            topic_name=self._settings.servicebus_topic_name
        )
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._sender:
            await self._sender.close()
        if self._client:
            await self._client.close()

    async def publish(self, message: TaskMessage) -> None:
        """Publish a task message to the topic."""
        if not self._sender:
            raise RuntimeError("Publisher not initialized. Use 'async with'.")

        with self._tracer.start_as_current_span(
            "message_bus.publish", kind=SpanKind.PRODUCER
        ) as span:
            span.set_attribute("task.id", message.task_id)
            span.set_attribute("session.id", message.session_id)
            span.set_attribute("source", message.source)
            span.set_attribute("target", message.target)
            span.set_attribute("message_type", message.message_type)
            if message.message_type == "request" and message.source != GATEWAY_SOURCE:
                # A delegation (supervisor -> specialist): the specialist's
                # task span is its child, so it stays in the turn's tree in Phoenix.
                eval_tracing.mark(span, eval_tracing.CHAIN, name=f"delegate.{message.target}")
                eval_tracing.set_input(span, message.payload.get("prompt", ""))

            properties: dict[str, str] = {
                "target": message.target,
                "source": message.source,
                "message_type": message.message_type,
            }
            # Adds `traceparent` (and `tracestate`) so consumers continue this trace.
            inject(properties)

            sb_message = ServiceBusMessage(
                body=json.dumps(message.to_dict()),
                session_id=message.session_id,
                message_id=message.task_id,
                correlation_id=message.parent_task_id or message.task_id,
                application_properties=properties,
                time_to_live=timedelta(minutes=5),
            )

            await self._sender.send_messages(sb_message)
            add_span_attributes({"message_bus.published": True})


# ---------------------------------------------------------------------------
# Session Consumer
# ---------------------------------------------------------------------------

TaskHandler = Callable[[TaskMessage], Awaitable[dict[str, Any]]]


class SessionConsumer:
    """Consumes messages from a session-enabled subscription.

    Uses Azure Service Bus session receivers for proper session locking.
    Supports two modes:
      1. Accept a specific session by ID (used by supervisor for replies)
      2. Accept the next available session (used by specialists for tasks)

    Usage:
        # Accept a specific session (supervisor collecting replies)
        async with SessionConsumer("supervisor-replies") as consumer:
            session = await consumer.accept_session(session_id="abc-123")
            if session:
                messages = await consumer.receive_messages(session)
                for sb_msg, task in messages:
                    await consumer.complete_message(sb_msg, session)

        # Accept next available session (specialist processing tasks)
        async with SessionConsumer("hr") as consumer:
            session = await consumer.accept_next_session(max_wait_time=10.0)
            if session:
                messages = await consumer.receive_messages(session)
                for sb_msg, task in messages:
                    result = await process(task)
                    await consumer.complete_message(sb_msg, session)
                await consumer.release_session(session)
    """

    def __init__(self, subscription_name: str) -> None:
        self._subscription_name = subscription_name
        self._settings = get_settings()
        self._client: ServiceBusClient | None = None
        self._lock_renewer: AutoLockRenewer | None = None
        self._tracer = get_tracer(f"session-consumer-{subscription_name}")

    async def __aenter__(self) -> SessionConsumer:
        self._client = _get_servicebus_client()
        # Session locks last the subscription's lock duration (1 minute); the
        # supervisor waits up to ~2 minutes for replies and a specialist's LLM
        # calls can take longer than a minute, so keep held sessions renewed.
        self._lock_renewer = AutoLockRenewer(max_lock_renewal_duration=SESSION_LOCK_RENEWAL_SECONDS)
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._lock_renewer:
            await self._lock_renewer.close()
        if self._client:
            await self._client.close()

    async def accept_session(
        self, session_id: str, max_wait_time: float = 30.0
    ) -> ServiceBusSessionReceiver | None:
        """Accept a specific session by ID.

        Used by the supervisor to collect replies for a known session.
        Returns None if the session is not available within max_wait_time.
        """
        with self._tracer.start_as_current_span("session.accept_by_id") as span:
            span.set_attribute("session.id", session_id)
            span.set_attribute("subscription", self._subscription_name)

            receiver = await self._open_session(session_id, max_wait_time)
            span.set_attribute("session.accepted", receiver is not None)
            return receiver

    async def accept_next_session(
        self, max_wait_time: float = 10.0
    ) -> ServiceBusSessionReceiver | None:
        """Accept the next available session.

        Used by specialists to grab any pending session for processing.
        Returns None if no session is available within max_wait_time.
        """
        with self._tracer.start_as_current_span("session.accept_next") as span:
            span.set_attribute("subscription", self._subscription_name)

            receiver = await self._open_session(NEXT_AVAILABLE_SESSION, max_wait_time)
            span.set_attribute("session.accepted", receiver is not None)
            if receiver is not None:
                span.set_attribute("session.id", session_id_of(receiver))
            return receiver

    async def _open_session(
        self, session_id: str | ServiceBusSessionFilter, max_wait_time: float
    ) -> ServiceBusSessionReceiver | None:
        """Create a session receiver and open it, which locks the session.

        get_subscription_receiver() only builds the receiver; opening it is what
        accepts the session. Returns None when no session is available in time.
        """
        receiver = self._client.get_subscription_receiver(
            topic_name=self._settings.servicebus_topic_name,
            subscription_name=self._subscription_name,
            session_id=session_id,
            receive_mode=ServiceBusReceiveMode.PEEK_LOCK,
            max_wait_time=max_wait_time,
            auto_lock_renewer=self._lock_renewer,
        )
        try:
            await receiver.__aenter__()
            return receiver
        except (OperationTimeoutError, SessionCannotBeLockedError) as exc:
            # No session available yet, or another consumer holds it.
            add_span_attributes({"session.accept_error": str(exc)})
        except Exception:
            # Anything else (auth, RBAC, network) must be visible: it means the
            # consumer can never receive.
            logger.warning(
                "%s: could not open a Service Bus session", self._subscription_name, exc_info=True
            )
        await receiver.close()
        return None

    async def receive_messages(
        self,
        session: ServiceBusSessionReceiver,
        max_messages: int = 10,
        max_wait_time: float = 5.0,
    ) -> list[tuple[ServiceBusMessage, TaskMessage]]:
        """Receive messages from an accepted session.

        Returns a list of (raw_service_bus_message, parsed_task_message) tuples.
        """
        with self._tracer.start_as_current_span("session.receive") as span:
            span.set_attribute("session.id", session_id_of(session))
            span.set_attribute("subscription", self._subscription_name)

            sb_messages = await session.receive_messages(
                max_message_count=max_messages,
                max_wait_time=max_wait_time,
            )

            tasks: list[tuple[ServiceBusMessage, TaskMessage]] = []
            for sb_msg in sb_messages:
                try:
                    data = json.loads(message_text(sb_msg))
                    task = TaskMessage.from_dict(data)
                    tasks.append((sb_msg, task))
                except (json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError) as exc:
                    add_span_attributes({"session.parse_error": str(exc)})
                    logger.warning(
                        "%s: dead-lettering unparseable message in session %s: %s",
                        self._subscription_name,
                        session_id_of(session),
                        exc,
                    )
                    await session.dead_letter_message(sb_msg)

            span.set_attribute("messages.received", len(tasks))
            return tasks

    async def complete_message(
        self, sb_message: ServiceBusMessage, session: ServiceBusSessionReceiver
    ) -> None:
        """Mark a message as completed (removes from subscription)."""
        await session.complete_message(sb_message)

    async def abandon_message(
        self, sb_message: ServiceBusMessage, session: ServiceBusSessionReceiver
    ) -> None:
        """Abandon a message (makes it available for redelivery)."""
        await session.abandon_message(sb_message)

    async def dead_letter_message(
        self, sb_message: ServiceBusMessage, session: ServiceBusSessionReceiver, reason: str = ""
    ) -> None:
        """Move a message to the dead-letter queue."""
        await session.dead_letter_message(sb_message, reason=reason or "Processing failed")

    async def release_session(self, session: ServiceBusSessionReceiver) -> None:
        """Release a session so other consumers can process it.

        Closes the session receiver, which releases the session lock.
        """
        with self._tracer.start_as_current_span("session.release") as span:
            span.set_attribute("session.id", session_id_of(session))
            await session.close()

    async def set_session_state(
        self, session: ServiceBusSessionReceiver, state: dict[str, Any]
    ) -> None:
        """Set the session state (arbitrary metadata stored by Service Bus)."""
        state_bytes = json.dumps(state).encode("utf-8")
        await session.set_session_state(ServiceBusSessionState(state_bytes))

    async def get_session_state(self, session: ServiceBusSessionReceiver) -> dict[str, Any] | None:
        """Get the session state."""
        state = await session.get_session_state()
        if state and state.state_bytes:
            try:
                return json.loads(state.state_bytes.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return None
        return None


# ---------------------------------------------------------------------------
# Workflow Orchestrator (for supervisor)
# ---------------------------------------------------------------------------


class WorkflowOrchestrator:
    """High-level orchestrator for the supervisor agent.

    Publishes tasks to specialists and collects their replies asynchronously
    using Service Bus sessions for correlation.

    The supervisor:
      1. Generates a unique session_id for each user request
      2. Publishes tasks to the topic with that session_id
      3. Accepts the specific session on the supervisor-replies subscription
      4. Receives all reply messages within that session
      5. Releases the session when done

    Usage:
        orchestrator = WorkflowOrchestrator()
        results = await orchestrator.fan_out(
            prompt="What is the PTO policy?",
            targets=["hr", "research"],
            caller_oid="...",
            caller_groups=["..."],
            bearer_token="...",  # user token; exchanged for an MCP token, never published
        )
    """

    def __init__(self) -> None:
        self._settings = get_settings()
        self._tracer = get_tracer("workflow-orchestrator")

    async def fan_out(
        self,
        prompt: str,
        targets: list[str],
        caller_oid: str = "",
        caller_groups: list[str] | None = None,
        bearer_token: str = "",
        mcp_token: str = "",
        prompts: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Fan out a task to multiple specialists and collect results.

        `prompts` (target -> question) gives a specialist its own question (its
        rewrite from the context it may receive); others get `prompt`.

        Pass either the user's `bearer_token` (exchanged here for an MCP token)
        or an `mcp_token` already obtained by OBO (the inbox worker's case: the
        user token was exchanged when the request was accepted).

        Returns a dict with 'results' (name -> content), 'errors' (name -> error)
        and 'denied' (the targets refused by the delegation policy, also in
        'errors'), so the supervisor can tell the user they lack access instead
        of reporting a failure. Every error is also logged. 'document_groups'
        (name -> the ACL groups the reply was built from, None if the
        specialist did not report them) feeds the reply's labels
        (igm_shared.labels).
        """
        outcome = await self._fan_out(
            prompt, targets, caller_oid, caller_groups, bearer_token, mcp_token, prompts
        )
        outcome["denied"] = sorted(
            t for t, e in outcome["errors"].items() if str(e).startswith(DELEGATION_DENIED_PREFIX)
        )
        for target in outcome["results"]:
            record_fanout(target, "success")
        for target, error in outcome["errors"].items():
            record_fanout(target, "timeout" if "Timed out" in str(error) else "error")
            logger.warning(
                "Specialist %s failed (session %s, caller %s): %s",
                target,
                outcome.get("session_id", ""),
                caller_oid,
                error,
            )
        return outcome

    async def _fan_out(
        self,
        prompt: str,
        targets: list[str],
        caller_oid: str,
        caller_groups: list[str] | None,
        bearer_token: str,
        mcp_token: str = "",
        prompts: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        # If Service Bus is not configured, return empty results
        has_fqns = self._settings.servicebus_fully_qualified_namespace
        has_conn_str = self._settings.servicebus_connection_string
        if not has_fqns and not has_conn_str:
            return {"results": {}, "errors": dict.fromkeys(targets, "Service Bus not configured")}

        session_id = str(uuid.uuid4())
        parent_task_id = str(uuid.uuid4())

        with self._tracer.start_as_current_span("workflow.fan_out") as span:
            span.set_attribute("session.id", session_id)
            span.set_attribute("targets", ",".join(targets))
            span.set_attribute("prompt.length", len(prompt))
            eval_tracing.mark(span, eval_tracing.CHAIN, name="fan_out")
            eval_tracing.set_input(span, {"targets": targets, "questions": prompts or {}})

            # Enforce the delegation policy before anything is published.
            results: dict[str, Any] = {}
            errors: dict[str, Any] = {}
            document_groups: dict[str, list[str] | None] = {}
            allowed: list[str] = []
            for target in targets:
                try:
                    authorize_delegation(target, caller_groups or [])
                    # Kill switch: the specialist (agent) or this delegation route.
                    await enforce(
                        "fan_out",
                        agent=target,
                        route=f"{this_agent('supervisor')}:{target}",
                        caller_oid=caller_oid,
                    )
                    allowed.append(target)
                except KillSwitchEngaged as exc:
                    errors[target] = str(exc)
                except DelegationDenied as exc:
                    errors[target] = f"{DELEGATION_DENIED_PREFIX}{exc}"
                    security_event(
                        "delegation_denied", str(exc), caller_oid=caller_oid, target=target
                    )
            span.set_attribute("targets.denied", ",".join(errors))
            if not allowed:
                return {"results": results, "errors": errors, "session_id": session_id}

            # The user's token also works against APIM, so it is never published.
            # Exchange it for an MCP-only token; None only in local dev (no tenant).
            if not mcp_token:
                try:
                    exchanged = await exchange_token(bearer_token, self._settings.mcp_api_scope)
                except OboError as exc:
                    for target in allowed:
                        errors[target] = f"Token exchange failed: {exc}"
                    return {"results": results, "errors": errors, "session_id": session_id}
                mcp_token = exchanged or bearer_token

            # Seal the token for each specialist; only that specialist can open it.
            sealed: dict[str, dict[str, str]] = {}
            for target in allowed:
                try:
                    sealed[target] = await seal(mcp_token, target)
                except TaskTokenError as exc:
                    errors[target] = f"Token sealing failed: {exc}"
            allowed = [t for t in allowed if t in sealed]
            if not allowed:
                return {"results": results, "errors": errors, "session_id": session_id}

            # Publish one message per allowed specialist. Caller identity travels
            # only inside the sealed token; specialists derive oid/groups from it.
            async with MessageBusPublisher() as publisher:
                for target in allowed:
                    task = TaskMessage(
                        task_id=str(uuid.uuid4()),
                        session_id=session_id,
                        source="supervisor",
                        target=target,
                        message_type="request",
                        payload={
                            "prompt": (prompts or {}).get(target) or prompt,
                            "mcp_token": sealed[target],
                        },
                        caller_oid=caller_oid,
                        caller_groups=caller_groups or [],
                        parent_task_id=parent_task_id,
                    )
                    await publisher.publish(task)
            logger.info("Published tasks to %s (session %s)", sorted(allowed), session_id)

            # Collect replies using session-aware consumer
            expected = set(allowed)

            async with SessionConsumer("supervisor-replies") as consumer:
                # Accept the specific session for our request
                session = await consumer.accept_session(session_id=session_id, max_wait_time=5.0)

                if session is None:
                    # Session not yet available — specialists may still be processing.
                    # Poll with short waits until the session appears or timeout.
                    deadline = datetime.now(UTC) + timedelta(seconds=120)
                    while session is None and datetime.now(UTC) < deadline:
                        await asyncio.sleep(2.0)
                        session = await consumer.accept_session(
                            session_id=session_id, max_wait_time=5.0
                        )

                if session is None:
                    for target in expected:
                        errors[target] = "Timed out waiting for specialist response"
                    span.set_attribute("errors.count", len(errors))
                    return {"results": results, "errors": errors, "session_id": session_id}

                # Receive all messages in the session
                deadline = datetime.now(UTC) + timedelta(seconds=120)
                while expected and datetime.now(UTC) < deadline:
                    messages = await consumer.receive_messages(
                        session, max_messages=len(expected), max_wait_time=10.0
                    )

                    for sb_msg, task in messages:
                        if task.message_type == "reply":
                            source = task.source
                            if task.payload.get("error"):
                                errors[source] = task.payload["error"]
                            else:
                                results[source] = task.payload.get("content", "")
                                groups = task.payload.get("document_groups")
                                document_groups[source] = (
                                    [str(g) for g in groups] if isinstance(groups, list) else None
                                )
                            expected.discard(source)

                        await consumer.complete_message(sb_msg, session)

                # Release the session
                await consumer.release_session(session)

            # Mark any remaining targets as timed out
            for target in expected:
                errors[target] = errors.get(target, "Timed out waiting for specialist response")

            span.set_attribute("results.count", len(results))
            span.set_attribute("errors.count", len(errors))
            eval_tracing.set_output(span, {"results": results, "errors": errors})
            logger.info(
                "Session %s done: results from %s, errors from %s",
                session_id,
                sorted(results),
                sorted(errors),
            )

            return {
                "results": results,
                "errors": errors,
                "document_groups": document_groups,
                "session_id": session_id,
            }


# ---------------------------------------------------------------------------
# Legacy alias
# ---------------------------------------------------------------------------

# MessageBusConsumer is kept as a backward-compatible alias for SessionConsumer.
# New code should use SessionConsumer directly.
MessageBusConsumer = SessionConsumer


class AgentWorker:
    """Background worker that processes session-enabled subscriptions.

    Runs in a loop, accepting sessions as they become available and processing
    all messages within each session. Designed to be started as a background
    task in the FastAPI app lifespan.

    The worker:
      1. Accepts the next available session (blocks until one is available)
      2. Receives all messages within that session
      3. Processes each message and publishes a reply
      4. Releases the session when all messages are processed

    Usage:
        worker = AgentWorker("hr", handler_function)
        await worker.start()  # Runs forever
    """

    def __init__(
        self,
        subscription_name: str,
        handler: TaskHandler,
        poll_interval: float = WORKER_SESSION_WAIT_SECONDS,
        agent: str | None = None,
    ) -> None:
        self._subscription_name = subscription_name
        # The agent this worker acts as: its task token key, kill switch ID,
        # delegation target and reply source. Defaults to the subscription name.
        self._agent = agent or subscription_name
        self._handler = handler
        self._poll_interval = poll_interval
        self._running = False
        self._tracer = get_tracer(f"agent-worker-{subscription_name}")

    async def start(self) -> None:
        """Start processing sessions (runs indefinitely)."""
        self._running = True

        while self._running:
            try:
                async with SessionConsumer(self._subscription_name) as consumer:
                    while self._running:
                        # Accept the next available session
                        session = await consumer.accept_next_session(
                            max_wait_time=self._poll_interval
                        )

                        if session is None:
                            # No sessions available — wait and retry
                            await asyncio.sleep(0.5)
                            continue

                        session_id = session_id_of(session)
                        with self._tracer.start_as_current_span(
                            f"agent_worker.session_{session_id}"
                        ) as span:
                            span.set_attribute("session.id", session_id)
                            span.set_attribute("subscription", self._subscription_name)

                            try:
                                # Receive all messages in this session
                                all_messages: list[tuple[ServiceBusMessage, TaskMessage]] = []
                                deadline = datetime.now(UTC) + timedelta(seconds=30)

                                while datetime.now(UTC) < deadline:
                                    messages = await consumer.receive_messages(
                                        session, max_messages=10, max_wait_time=2.0
                                    )
                                    if not messages:
                                        break
                                    all_messages.extend(messages)

                                span.set_attribute("messages.received", len(all_messages))

                                # Process each message
                                for sb_msg, task in all_messages:
                                    await self._process(consumer, session, sb_msg, task)

                            except Exception as exc:
                                span.set_attribute("session.error", str(exc))
                                logger.warning(
                                    "%s: error in session %s",
                                    self._subscription_name,
                                    session_id,
                                    exc_info=True,
                                )
                            finally:
                                # Always release the session when done
                                await consumer.release_session(session)

            except Exception as exc:
                # Connection error — log and reconnect
                add_span_attributes({"agent_worker.connection_error": str(exc)})
                logger.warning(
                    "%s: Service Bus connection error; reconnecting in 5s",
                    self._subscription_name,
                    exc_info=True,
                )
                await asyncio.sleep(5)

    def _is_stale(self, sb_msg: ServiceBusMessage, task: TaskMessage) -> bool:
        """True if the task is older than TASK_MAX_AGE_SECONDS."""
        sent = getattr(sb_msg, "enqueued_time_utc", None)
        if not isinstance(sent, datetime):
            try:
                sent = datetime.fromisoformat(task.timestamp)
            except (TypeError, ValueError):
                return True
        if sent.tzinfo is None:
            sent = sent.replace(tzinfo=UTC)
        max_age = timedelta(seconds=get_settings().task_max_age_seconds)
        return datetime.now(UTC) - sent > max_age

    async def _authorize(self, task: TaskMessage) -> None:
        """Unseal and verify the MCP token, then check the delegation policy.

        The token must be a delegated (user) token for the MCP API. Overwrites
        the message's caller fields with the verified identity, so handlers
        never act on identity claims taken from the message body.
        """
        s = get_settings()
        token = await open_sealed(task.payload.get("mcp_token"), self._agent)
        audiences = {a for a in (s.mcp_api_audience, s.mcp_api_client_id) if a}
        caller = await verify_token(token, audiences=audiences, require_delegated=True)
        authorize_delegation(self._agent, caller.groups)
        task.caller_oid = caller.oid
        task.caller_groups = caller.groups
        task.mcp_token = token

    async def _reply(self, task: TaskMessage, session_id: str, payload: dict[str, Any]) -> None:
        reply = TaskMessage(
            task_id=str(uuid.uuid4()),
            session_id=session_id,
            source=self._agent,
            target="supervisor",
            message_type="reply",
            payload=payload,
            caller_oid=task.caller_oid,
            caller_groups=task.caller_groups,
            parent_task_id=task.task_id,
        )
        async with MessageBusPublisher() as publisher:
            await publisher.publish(reply)

    async def _process(
        self,
        consumer: SessionConsumer,
        session: ServiceBusSessionReceiver,
        sb_msg: ServiceBusMessage,
        task: TaskMessage,
    ) -> None:
        """Authorize, handle, and reply to one task message."""
        session_id = session_id_of(session)
        # Continue the publisher's trace so the request is one end-to-end trace,
        # with its baggage (the conversation turn's IDs) current for logs and spans.
        with (
            attached(_trace_context(sb_msg)),
            self._tracer.start_as_current_span(
                "agent_worker.process", kind=SpanKind.CONSUMER
            ) as task_span,
        ):
            task_span.set_attribute("task.id", task.task_id)
            task_span.set_attribute("session.id", session_id)
            task_span.set_attribute("source", task.source)
            task_span.set_attribute("subscription", self._subscription_name)
            # The agent handling the task, for the eval platform. A request
            # queued by the gateway (the entry agent's inbox) starts the turn.
            eval_tracing.mark(
                task_span,
                eval_tracing.AGENT,
                name=self._agent,
                root=task.source == GATEWAY_SOURCE,
            )
            eval_tracing.set_input(task_span, task.payload.get("prompt", ""))
            started = time.perf_counter()
            logger.info(
                "%s: received task %s (session %s)",
                self._subscription_name,
                task.task_id,
                session_id,
                extra={
                    "event_category": "conversation",
                    "task_id": task.task_id,
                    "prompt_redacted": redact(str(task.payload.get("prompt", ""))),
                },
            )

            if self._is_stale(sb_msg, task):
                # The supervisor has likely given up; drop it rather than keep a token.
                task_span.set_attribute("task.expired", True)
                logger.warning(
                    "%s: task %s expired before processing", self._subscription_name, task.task_id
                )
                await self._reply(
                    task,
                    session_id,
                    {"error": "Task expired before processing", "outcome": "error"},
                )
                await consumer.complete_message(sb_msg, session)
                record_task("expired", _elapsed_ms(started), self._agent)
                return

            try:
                # Kill switch: this specialist, or the route from the sender.
                await enforce(
                    "agent_worker",
                    agent=self._agent,
                    route=f"{task.source or '*'}:{self._agent}",
                )
            except KillSwitchEngaged as exc:
                # Reply so the supervisor doesn't wait; the task is not processed.
                task_span.set_attribute("kill_switch.blocked", exc.kill.label)
                await self._reply(task, session_id, {"error": str(exc), "outcome": "killed"})
                await consumer.complete_message(sb_msg, session)
                record_task("killed", _elapsed_ms(started), self._agent)
                return

            try:
                await self._authorize(task)
            except (TokenValidationError, DelegationDenied, TaskTokenError) as exc:
                # Reply so the supervisor doesn't wait for a timeout, and keep the
                # rejected message in the dead-letter queue for investigation.
                task_span.set_attribute("authorization.denied", str(exc))
                logger.warning(
                    "%s: task %s unauthorized: %s", self._subscription_name, task.task_id, exc
                )
                security_event(
                    _UNAUTHORIZED_EVENTS[type(exc)],
                    str(exc),
                    # The message body is untrusted: this is only what it claims.
                    claimed_caller_oid=task.caller_oid,
                    task_id=task.task_id,
                    subscription=self._subscription_name,
                    level=logging.ERROR if isinstance(exc, TaskTokenError) else logging.WARNING,
                )
                await self._reply(
                    task, session_id, {"error": f"Unauthorized: {exc}", "outcome": "error"}
                )
                await consumer.dead_letter_message(sb_msg, session, reason="Unauthorized")
                record_task("unauthorized", _elapsed_ms(started), self._agent)
                return

            try:
                result = await self._handler(task)
                if result.get("error"):
                    logger.warning(
                        "%s: task %s failed: %s",
                        self._subscription_name,
                        task.task_id,
                        result["error"],
                    )
                # The answer as the agent returned it (the entry agent's is
                # already moderated: InboxWorker._run).
                eval_tracing.set_output(task_span, result.get("content") or result.get("error", ""))
                task_span.set_attribute(
                    eval_tracing.OUTCOME,
                    str(result.get("outcome") or ("error" if result.get("error") else "completed")),
                )
                await self._reply(task, session_id, result)
                await consumer.complete_message(sb_msg, session)
                task_span.set_attribute("processing.success", True)
                logger.info(
                    "%s: replied to task %s",
                    self._subscription_name,
                    task.task_id,
                    extra={
                        "event_category": "conversation",
                        "task_id": task.task_id,
                        "answer_redacted": redact(str(result.get("content", ""))),
                    },
                )
                record_task(
                    "error" if result.get("error") else "success",
                    _elapsed_ms(started),
                    self._agent,
                )
            except Exception as exc:
                task_span.set_attribute("processing.error", str(exc))
                logger.exception(
                    "%s: task %s crashed; dead-lettering", self._subscription_name, task.task_id
                )
                await consumer.dead_letter_message(sb_msg, session, reason=str(exc))
                record_task("crashed", _elapsed_ms(started), self._agent)

    async def stop(self) -> None:
        """Stop processing messages."""
        self._running = False
