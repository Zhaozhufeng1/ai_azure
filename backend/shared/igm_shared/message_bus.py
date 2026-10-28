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
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from azure.identity import DefaultAzureCredential
from azure.servicebus import ServiceBusMessage, ServiceBusReceiveMode

# ServiceBusSessionState was removed in newer SDK versions.
# We use a simple bytes wrapper instead.
class ServiceBusSessionState:
    """Simple wrapper for session state bytes (compat shim)."""

    def __init__(self, state_bytes: bytes) -> None:
        self.state_bytes = state_bytes
from azure.servicebus.aio import ServiceBusClient, ServiceBusSender

# In newer SDK versions (>=7.15), ServiceBusSessionReceiver was removed.
# The unified ServiceBusReceiver is used for both session and non-session subscriptions.
# We alias it here for backward compatibility.
from azure.servicebus.aio._servicebus_receiver_async import ServiceBusReceiver as ServiceBusSessionReceiver  # noqa: E501

from .config import get_settings
from .telemetry import add_span_attributes, get_tracer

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
    caller_oid: str = ""
    caller_groups: list[str] = field(default_factory=list)
    parent_task_id: str = ""  # For chaining/nesting workflows
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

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
            "task_id", "session_id", "source", "target", "message_type",
            "payload", "caller_oid", "caller_groups", "parent_task_id", "timestamp",
        }
        filtered = {k: v for k, v in data.items() if k in valid_fields}
        return cls(**filtered)


# ---------------------------------------------------------------------------
# Client factory
# ---------------------------------------------------------------------------


def _get_servicebus_client() -> ServiceBusClient:
    """Create a ServiceBusClient using managed identity or connection string."""
    settings = get_settings()

    # In production, use managed identity via the fully qualified namespace
    if settings.servicebus_fully_qualified_namespace:
        credential = DefaultAzureCredential()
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

        with self._tracer.start_as_current_span("message_bus.publish") as span:
            span.set_attribute("task.id", message.task_id)
            span.set_attribute("session.id", message.session_id)
            span.set_attribute("source", message.source)
            span.set_attribute("target", message.target)
            span.set_attribute("message_type", message.message_type)

            sb_message = ServiceBusMessage(
                body=json.dumps(message.to_dict()),
                session_id=message.session_id,
                message_id=message.task_id,
                correlation_id=message.parent_task_id or message.task_id,
                application_properties={
                    "target": message.target,
                    "source": message.source,
                    "message_type": message.message_type,
                },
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
        self._tracer = get_tracer(f"session-consumer-{subscription_name}")

    async def __aenter__(self) -> SessionConsumer:
        self._client = _get_servicebus_client()
        return self

    async def __aexit__(self, *args: Any) -> None:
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

            try:
                receiver = await self._client.get_subscription_receiver(
                    topic_name=self._settings.servicebus_topic_name,
                    subscription_name=self._subscription_name,
                    session_id=session_id,
                    receive_mode=ServiceBusReceiveMode.PEEK_LOCK,
                )
                span.set_attribute("session.accepted", True)
                return receiver
            except Exception as exc:
                # Session may not be available yet or already consumed
                add_span_attributes({"session.accept_error": str(exc)})
                return None

    async def accept_next_session(
        self, max_wait_time: float = 10.0
    ) -> ServiceBusSessionReceiver | None:
        """Accept the next available session.

        Used by specialists to grab any pending session for processing.
        Returns None if no session is available within max_wait_time.
        """
        with self._tracer.start_as_current_span("session.accept_next") as span:
            span.set_attribute("subscription", self._subscription_name)

            try:
                receiver = await self._client.get_subscription_receiver(
                    topic_name=self._settings.servicebus_topic_name,
                    subscription_name=self._subscription_name,
                    receive_mode=ServiceBusReceiveMode.PEEK_LOCK,
                    max_wait_time=max_wait_time,
                )
                span.set_attribute("session.accepted", True)
                span.set_attribute("session.id", receiver.session_id)
                return receiver
            except Exception as exc:
                # No sessions available
                add_span_attributes({"session.accept_error": str(exc)})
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
            span.set_attribute("session.id", session.session_id)
            span.set_attribute("subscription", self._subscription_name)

            sb_messages = await session.receive_messages(
                max_message_count=max_messages,
                max_wait_time=max_wait_time,
            )

            tasks: list[tuple[ServiceBusMessage, TaskMessage]] = []
            for sb_msg in sb_messages:
                try:
                    data = json.loads(str(sb_msg.body))
                    task = TaskMessage.from_dict(data)
                    tasks.append((sb_msg, task))
                except (json.JSONDecodeError, KeyError, TypeError) as exc:
                    add_span_attributes({"session.parse_error": str(exc)})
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
            span.set_attribute("session.id", session.session_id)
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
            bearer_token="...",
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
    ) -> dict[str, Any]:
        """Fan out a task to multiple specialists and collect results.

        Returns a dict with 'results' (name -> content) and 'errors' (name -> error).
        """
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

            # Publish one message per target specialist
            async with MessageBusPublisher() as publisher:
                for target in targets:
                    task = TaskMessage(
                        task_id=str(uuid.uuid4()),
                        session_id=session_id,
                        source="supervisor",
                        target=target,
                        message_type="request",
                        payload={
                            "prompt": prompt,
                            "bearer_token": bearer_token,
                            "caller_oid": caller_oid,
                            "caller_groups": caller_groups or [],
                        },
                        caller_oid=caller_oid,
                        caller_groups=caller_groups or [],
                        parent_task_id=parent_task_id,
                    )
                    await publisher.publish(task)

            # Collect replies using session-aware consumer
            results: dict[str, Any] = {}
            errors: dict[str, Any] = {}
            expected = set(targets)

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
                            expected.discard(source)

                        await consumer.complete_message(sb_msg, session)

                # Release the session
                await consumer.release_session(session)

            # Mark any remaining targets as timed out
            for target in expected:
                errors[target] = errors.get(target, "Timed out waiting for specialist response")

            span.set_attribute("results.count", len(results))
            span.set_attribute("errors.count", len(errors))

            return {
                "results": results,
                "errors": errors,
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
        poll_interval: float = 1.0,
    ) -> None:
        self._subscription_name = subscription_name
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

                        session_id = session.session_id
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
                                    with self._tracer.start_as_current_span(
                                        f"agent_worker.process_{task.task_id}"
                                    ) as task_span:
                                        task_span.set_attribute("task.id", task.task_id)
                                        task_span.set_attribute("session.id", session_id)
                                        task_span.set_attribute("source", task.source)

                                        try:
                                            result = await self._handler(task)

                                            # Publish reply back to the topic
                                            reply = TaskMessage(
                                                task_id=str(uuid.uuid4()),
                                                session_id=session_id,
                                                source=self._subscription_name,
                                                target="supervisor",
                                                message_type="reply",
                                                payload=result,
                                                caller_oid=task.caller_oid,
                                                caller_groups=task.caller_groups,
                                                parent_task_id=task.task_id,
                                            )

                                            async with MessageBusPublisher() as publisher:
                                                await publisher.publish(reply)

                                            await consumer.complete_message(sb_msg, session)
                                            task_span.set_attribute("processing.success", True)

                                        except Exception as exc:
                                            task_span.set_attribute("processing.error", str(exc))
                                            await consumer.dead_letter_message(
                                                sb_msg, session, reason=str(exc)
                                            )

                            except Exception as exc:
                                span.set_attribute("session.error", str(exc))
                            finally:
                                # Always release the session when done
                                await consumer.release_session(session)

            except Exception as exc:
                # Connection error — log and reconnect
                add_span_attributes({"agent_worker.connection_error": str(exc)})
                await asyncio.sleep(5)

    async def stop(self) -> None:
        """Stop processing messages."""
        self._running = False
