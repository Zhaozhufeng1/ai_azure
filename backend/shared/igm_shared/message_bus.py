"""Async message bus client for agent workflow orchestration via Azure Service Bus.

Provides:
  - `MessageBusPublisher` — publishes tasks to the agent-tasks topic
  - `MessageBusConsumer` — consumes tasks from a filtered subscription
  - `WorkflowOrchestrator` — high-level supervisor orchestrator that fans out
    tasks to specialists and collects results asynchronously

Uses Azure SDK with managed identity (DefaultAzureCredential) in production
and connection string fallback for local development.

Architecture:
  Supervisor                    Service Bus Topic                Specialists
     |                              |                               |
     |--- Publish task (session) -->|                               |
     |                              |--- SQL filter -> HR sub ----->|
     |                              |--- SQL filter -> Rsch sub --->|
     |                              |                               |
     |                              |<-- Publish reply (session) ---|
     |<-- Consume reply (session) --|                               |
     |                              |                               |
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from azure.identity import DefaultAzureCredential
from azure.servicebus import ServiceBusMessage, ServiceBusReceiveMode
from azure.servicebus.aio import ServiceBusClient, ServiceBusReceiver, ServiceBusSender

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
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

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
        return cls(**data)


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
        return ServiceBusClient.from_connection_string(
            settings.servicebus_connection_string
        )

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
# Consumer
# ---------------------------------------------------------------------------

TaskHandler = Callable[[TaskMessage], Awaitable[dict[str, Any]]]


class MessageBusConsumer:
    """Consumes task messages from a subscription with session support.

    Usage:
        async with MessageBusConsumer("hr") as consumer:
            messages = await consumer.receive_messages()
            for sb_msg, task in messages:
                result = await process(task)
                await consumer.complete_message(sb_msg)
    """

    def __init__(self, subscription_name: str) -> None:
        self._subscription_name = subscription_name
        self._settings = get_settings()
        self._client: ServiceBusClient | None = None
        self._receiver: ServiceBusReceiver | None = None
        self._tracer = get_tracer(f"message-bus-consumer-{subscription_name}")

    async def __aenter__(self) -> MessageBusConsumer:
        self._client = _get_servicebus_client()
        self._receiver = self._client.get_subscription_receiver(
            topic_name=self._settings.servicebus_topic_name,
            subscription_name=self._subscription_name,
            receive_mode=ServiceBusReceiveMode.PEEK_LOCK,
        )
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._receiver:
            await self._receiver.close()
        if self._client:
            await self._client.close()

    async def receive_messages(
        self, max_messages: int = 10, max_wait_time: float = 5.0
    ) -> list[tuple[ServiceBusMessage, TaskMessage]]:
        """Receive a batch of messages from the subscription.

        Returns a list of (raw_service_bus_message, parsed_task_message) tuples.
        """
        if not self._receiver:
            raise RuntimeError("Consumer not initialized. Use 'async with'.")

        with self._tracer.start_as_current_span("message_bus.receive") as span:
            sb_messages = await self._receiver.receive_messages(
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
                    add_span_attributes({"message_bus.parse_error": str(exc)})
                    await self._receiver.dead_letter_message(sb_msg)

            span.set_attribute("messages.received", len(tasks))
            return tasks

    async def complete_message(self, sb_message: ServiceBusMessage) -> None:
        """Mark a message as completed (removes from subscription)."""
        if self._receiver:
            await self._receiver.complete_message(sb_message)

    async def abandon_message(self, sb_message: ServiceBusMessage) -> None:
        """Abandon a message (makes it available for redelivery)."""
        if self._receiver:
            await self._receiver.abandon_message(sb_message)

    async def dead_letter_message(self, sb_message: ServiceBusMessage, reason: str = "") -> None:
        """Move a message to the dead-letter queue."""
        if self._receiver:
            await self._receiver.dead_letter_message(
                sb_message, reason=reason or "Processing failed"
            )


# ---------------------------------------------------------------------------
# Workflow Orchestrator (for supervisor)
# ---------------------------------------------------------------------------


class WorkflowOrchestrator:
    """High-level orchestrator for the supervisor agent.

    Publishes tasks to specialists and collects their replies asynchronously
    using Service Bus sessions for correlation.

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
        if not self._settings.servicebus_fully_qualified_namespace and not self._settings.servicebus_connection_string:
            return {"results": {}, "errors": {t: "Service Bus not configured" for t in targets}}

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

            # Collect replies from the supervisor-replies subscription
            results: dict[str, Any] = {}
            errors: dict[str, Any] = {}
            expected = set(targets)

            async with MessageBusConsumer("supervisor-replies") as consumer:
                # Poll for replies with a timeout
                deadline = datetime.now(timezone.utc) + timedelta(seconds=120)

                while expected and datetime.now(timezone.utc) < deadline:
                    messages = await consumer.receive_messages(
                        max_messages=len(expected), max_wait_time=10.0
                    )

                    for sb_msg, task in messages:
                        # Only process messages for our session
                        if task.session_id != session_id:
                            await consumer.abandon_message(sb_msg)
                            continue

                        if task.message_type == "reply":
                            source = task.source
                            if task.payload.get("error"):
                                errors[source] = task.payload["error"]
                            else:
                                results[source] = task.payload.get("content", "")
                            expected.discard(source)

                        await consumer.complete_message(sb_msg)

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
# Background worker for specialists
# ---------------------------------------------------------------------------


class AgentWorker:
    """Background worker that processes messages from a subscription.

    Runs in a loop, processing messages as they arrive. Designed to be
    started as a background task in the FastAPI app lifespan.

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
        """Start processing messages (runs indefinitely)."""
        self._running = True

        while self._running:
            try:
                async with MessageBusConsumer(self._subscription_name) as consumer:
                    while self._running:
                        messages = await consumer.receive_messages(
                            max_messages=10, max_wait_time=self._poll_interval
                        )

                        for sb_msg, task in messages:
                            with self._tracer.start_as_current_span(
                                f"agent_worker.process_{task.target}"
                            ) as span:
                                span.set_attribute("task.id", task.task_id)
                                span.set_attribute("session.id", task.session_id)
                                span.set_attribute("source", task.source)

                                try:
                                    result = await self._handler(task)

                                    # Publish reply back to the topic
                                    reply = TaskMessage(
                                        task_id=str(uuid.uuid4()),
                                        session_id=task.session_id,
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

                                    await consumer.complete_message(sb_msg)
                                    span.set_attribute("processing.success", True)

                                except Exception as exc:
                                    span.set_attribute("processing.error", str(exc))
                                    # Move to dead-letter after max_delivery_count retries
                                    await consumer.dead_letter_message(
                                        sb_msg, reason=str(exc)
                                    )

            except Exception as exc:
                # Connection error — log and reconnect
                add_span_attributes({"agent_worker.connection_error": str(exc)})
                await asyncio.sleep(5)

    async def stop(self) -> None:
        """Stop processing messages."""
        self._running = False