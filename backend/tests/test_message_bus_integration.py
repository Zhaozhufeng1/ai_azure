"""Integration tests for message bus components (Phase 3.4–3.7).

Tests MessageBusPublisher, SessionConsumer, AgentWorker, and
WorkflowOrchestrator with mocked Azure Service Bus SDK to verify
correct API call patterns, session handling, and error recovery
— without requiring actual Azure Service Bus deployments.
"""

from __future__ import annotations

import logging
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from azure.servicebus import NEXT_AVAILABLE_SESSION, ServiceBusReceiveMode
from azure.servicebus.aio import AutoLockRenewer
from stss_shared.message_bus import (
    AgentWorker,
    MessageBusPublisher,
    SessionConsumer,
    TaskMessage,
    WorkflowOrchestrator,
    session_id_of,
)

from tests.sb_mocks import no_session_receiver, sb_consumer_client, sb_receiver

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _setup_env(clean_env: None) -> None:  # noqa: ARG002
    """Set up environment variables for Service Bus."""
    import os

    os.environ["SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE"] = "test-namespace.servicebus.windows.net"
    os.environ["SERVICE_BUS_TOPIC_NAME"] = "agent-tasks"
    from stss_shared.config import get_settings

    get_settings.cache_clear()


def _dev_token(**claims: object) -> str:
    """An unsigned-in-effect JWT; accepted because AZURE_TENANT_ID is empty (dev mode)."""
    from jose import jwt

    claims = {"sub": "user-1", "oid": "user-1", "groups": ["HR"], "scp": "tool_access", **claims}
    return jwt.encode(claims, "dev")


def _make_task(**overrides: str | dict | list) -> TaskMessage:
    """Helper to create a TaskMessage with sensible defaults."""
    import uuid

    defaults: dict = {
        "task_id": str(uuid.uuid4()),
        "session_id": "test-session",
        "source": "supervisor",
        "target": "hr",
        "message_type": "request",
        "payload": {"prompt": "Test prompt", "mcp_token": {"plain": _dev_token()}},
    }
    defaults.update(overrides)
    return TaskMessage(**defaults)


# ---------------------------------------------------------------------------
# 3.4 MessageBusPublisher
# ---------------------------------------------------------------------------


class TestMessageBusPublisher:
    """MessageBusPublisher should publish messages to the topic."""

    @pytest.mark.asyncio
    async def test_publish_sends_message(self) -> None:
        """publish should send a ServiceBusMessage with correct properties."""
        mock_sender = AsyncMock()
        mock_client = AsyncMock()
        # get_topic_sender is synchronous in the Azure SDK
        mock_client.get_topic_sender = MagicMock(return_value=mock_sender)

        with patch("stss_shared.message_bus._get_servicebus_client", return_value=mock_client):
            task = _make_task()
            async with MessageBusPublisher() as publisher:
                await publisher.publish(task)

        # Verify sender was called
        mock_sender.send_messages.assert_called_once()
        sent = mock_sender.send_messages.call_args[0][0]

        # Verify message properties
        assert sent.session_id == task.session_id
        assert sent.message_id == task.task_id
        assert sent.application_properties["target"] == "hr"
        assert sent.application_properties["source"] == "supervisor"
        assert sent.application_properties["message_type"] == "request"

    @pytest.mark.asyncio
    async def test_publish_raises_when_not_initialized(self) -> None:
        """publish should raise if used outside 'async with'."""
        publisher = MessageBusPublisher()
        with pytest.raises(RuntimeError, match="not initialized"):
            await publisher.publish(_make_task())

    @pytest.mark.asyncio
    async def test_publish_closes_resources(self) -> None:
        """Publisher should close sender and client on exit."""
        mock_sender = AsyncMock()
        mock_client = AsyncMock()
        mock_client.get_topic_sender = MagicMock(return_value=mock_sender)

        with patch("stss_shared.message_bus._get_servicebus_client", return_value=mock_client):
            async with MessageBusPublisher() as publisher:
                await publisher.publish(_make_task())

        mock_sender.close.assert_awaited_once()
        mock_client.close.assert_awaited_once()


# ---------------------------------------------------------------------------
# 3.5 SessionConsumer
# ---------------------------------------------------------------------------


class TestSessionConsumer:
    """SessionConsumer should manage session-based message consumption."""

    @pytest.mark.asyncio
    async def test_accept_session_by_id(self) -> None:
        """accept_session should open (lock) a receiver for a known session."""
        mock_receiver = sb_receiver("test-session")
        mock_client = sb_consumer_client(mock_receiver)

        with patch("stss_shared.message_bus._get_servicebus_client", return_value=mock_client):
            async with SessionConsumer("supervisor-replies") as consumer:
                session = await consumer.accept_session(session_id="test-session")

        assert session is mock_receiver
        mock_client.get_subscription_receiver.assert_called_once_with(
            topic_name="agent-tasks",
            subscription_name="supervisor-replies",
            session_id="test-session",
            receive_mode=ServiceBusReceiveMode.PEEK_LOCK,
            max_wait_time=30.0,
            auto_lock_renewer=ANY,
        )
        mock_receiver.__aenter__.assert_awaited_once()
        # Held sessions outlive the 1-minute lock, so the lock must be auto-renewed.
        renewer = mock_client.get_subscription_receiver.call_args.kwargs["auto_lock_renewer"]
        assert isinstance(renewer, AutoLockRenewer)

    @pytest.mark.asyncio
    async def test_accept_session_returns_none_on_error(self) -> None:
        """accept_session should return None (and close the receiver) if unavailable."""
        unavailable = no_session_receiver()
        mock_client = sb_consumer_client(unavailable)

        with patch("stss_shared.message_bus._get_servicebus_client", return_value=mock_client):
            async with SessionConsumer("supervisor-replies") as consumer:
                session = await consumer.accept_session(session_id="missing-session")

        assert session is None
        unavailable.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unexpected_open_error_is_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        """Errors other than 'no session' (auth, RBAC) mean nothing is ever received."""
        broken = sb_receiver()
        broken.__aenter__.side_effect = PermissionError("Unauthorized access to 'Listen'")
        mock_client = sb_consumer_client(broken)

        with (
            caplog.at_level(logging.WARNING, logger="stss_shared.message_bus"),
            patch("stss_shared.message_bus._get_servicebus_client", return_value=mock_client),
        ):
            async with SessionConsumer("hr") as consumer:
                session = await consumer.accept_next_session(max_wait_time=1.0)

        assert session is None
        assert "hr: could not open a Service Bus session" in caplog.text
        assert "Unauthorized access" in caplog.text

    @pytest.mark.asyncio
    async def test_accept_next_session(self) -> None:
        """accept_next_session should ask for the next available session."""
        mock_receiver = sb_receiver("next-session")
        mock_client = sb_consumer_client(mock_receiver)

        with patch("stss_shared.message_bus._get_servicebus_client", return_value=mock_client):
            async with SessionConsumer("hr") as consumer:
                session = await consumer.accept_next_session(max_wait_time=5.0)

        assert session is mock_receiver
        assert session_id_of(session) == "next-session"
        kwargs = mock_client.get_subscription_receiver.call_args.kwargs
        assert kwargs["session_id"] == NEXT_AVAILABLE_SESSION

    @pytest.mark.asyncio
    async def test_receive_messages_parses_tasks(self) -> None:
        """receive_messages should parse ServiceBusMessage bodies into TaskMessages."""
        import json

        task = _make_task()
        sb_msg = MagicMock()
        sb_msg.body = json.dumps(task.to_dict())

        mock_receiver = sb_receiver("test-session")
        mock_receiver.receive_messages.return_value = [sb_msg]

        mock_client = sb_consumer_client(mock_receiver)

        with patch("stss_shared.message_bus._get_servicebus_client", return_value=mock_client):
            async with SessionConsumer("hr") as consumer:
                # First accept the session
                session = await consumer.accept_session(session_id="test-session")
                messages = await consumer.receive_messages(session)

        assert len(messages) == 1
        _, parsed = messages[0]
        assert parsed.task_id == task.task_id
        assert parsed.session_id == "test-session"
        assert parsed.source == "supervisor"

    @pytest.mark.asyncio
    async def test_receive_messages_reads_sdk_body(self) -> None:
        """The SDK's body is an iterable of byte chunks, not a string."""
        import json

        from azure.servicebus import ServiceBusMessage

        task = _make_task()
        sb_msg = MagicMock()
        sb_msg.body = ServiceBusMessage(json.dumps(task.to_dict())).body

        mock_receiver = sb_receiver("test-session")
        mock_receiver.receive_messages.return_value = [sb_msg]

        mock_client = sb_consumer_client(mock_receiver)

        with patch("stss_shared.message_bus._get_servicebus_client", return_value=mock_client):
            async with SessionConsumer("hr") as consumer:
                session = await consumer.accept_session(session_id="test-session")
                messages = await consumer.receive_messages(session)

        assert len(messages) == 1
        assert messages[0][1].task_id == task.task_id
        mock_receiver.dead_letter_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_receive_messages_dead_letters_invalid(self) -> None:
        """receive_messages should dead-letter unparseable messages."""
        sb_msg = MagicMock()
        sb_msg.body = "not valid json"

        mock_receiver = sb_receiver("test-session")
        mock_receiver.receive_messages.return_value = [sb_msg]

        mock_client = sb_consumer_client(mock_receiver)

        with patch("stss_shared.message_bus._get_servicebus_client", return_value=mock_client):
            async with SessionConsumer("hr") as consumer:
                session = await consumer.accept_session(session_id="test-session")
                messages = await consumer.receive_messages(session)

        assert len(messages) == 0
        mock_receiver.dead_letter_message.assert_called_once_with(sb_msg)

    @pytest.mark.asyncio
    async def test_complete_and_release(self) -> None:
        """complete_message and release_session should call the SDK correctly."""
        sb_msg = MagicMock()
        mock_receiver = sb_receiver("test-session")
        mock_client = sb_consumer_client(mock_receiver)

        with patch("stss_shared.message_bus._get_servicebus_client", return_value=mock_client):
            async with SessionConsumer("hr") as consumer:
                session = await consumer.accept_session(session_id="test-session")
                await consumer.complete_message(sb_msg, session)
                await consumer.release_session(session)

        mock_receiver.complete_message.assert_awaited_once_with(sb_msg)
        mock_receiver.close.assert_awaited_once()


# ---------------------------------------------------------------------------
# 3.6 AgentWorker
# ---------------------------------------------------------------------------


class TestAgentWorker:
    """AgentWorker should process sessions in a background loop."""

    @pytest.mark.asyncio
    async def test_worker_processes_session(self) -> None:
        """Worker should accept a session, process messages, and publish replies."""
        import json

        # Create a task message
        task = _make_task(source="supervisor", target="hr", message_type="request")
        sb_msg = MagicMock()
        sb_msg.body = json.dumps(task.to_dict())

        # Mock session receiver — return None on second call to break the loop
        mock_receiver = sb_receiver("test-session")
        mock_receiver.receive_messages.side_effect = [
            [sb_msg],  # First call returns messages
            [],  # Second call returns empty (end of session)
        ]

        # Mock publisher sender
        mock_sender = AsyncMock()
        mock_publisher_client = AsyncMock()
        mock_publisher_client.get_topic_sender = MagicMock(return_value=mock_sender)

        # Use a list to track calls to _get_servicebus_client
        call_count = 0

        def get_client_side_effect(*args: object, **kwargs: object) -> object:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # First call: SessionConsumer client
                client = sb_consumer_client(mock_receiver)
                return client
            # Subsequent calls: publisher client
            return mock_publisher_client

        with patch("stss_shared.message_bus._get_servicebus_client") as mock_get_client:
            mock_get_client.side_effect = get_client_side_effect

            async def handler(task: TaskMessage) -> dict:
                return {"content": f"Processed: {task.payload['prompt']}"}

            worker = AgentWorker("hr", handler, poll_interval=0.1)
            # Run for a short time then stop
            import asyncio

            async def run_and_stop() -> None:
                task_obj = asyncio.create_task(worker.start())
                await asyncio.sleep(0.5)
                await worker.stop()
                await task_obj

            await run_and_stop()

        # Verify the message was completed
        mock_receiver.complete_message.assert_called_once()

        # Verify a reply was published
        mock_sender.send_messages.assert_called_once()
        sent = mock_sender.send_messages.call_args[0][0]
        assert sent.application_properties["message_type"] == "reply"
        assert sent.application_properties["target"] == "supervisor"

    @pytest.mark.asyncio
    async def test_worker_handles_handler_error(self) -> None:
        """Worker should dead-letter messages when the handler raises."""
        import json

        task = _make_task()
        sb_msg = MagicMock()
        sb_msg.body = json.dumps(task.to_dict())

        mock_receiver = sb_receiver("test-session")
        mock_receiver.receive_messages.side_effect = [
            [sb_msg],
            [],
        ]

        mock_sender = AsyncMock()
        mock_publisher_client = AsyncMock()
        mock_publisher_client.get_topic_sender = MagicMock(return_value=mock_sender)

        call_count = 0

        def get_client_side_effect(*args: object, **kwargs: object) -> object:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                client = sb_consumer_client(mock_receiver)
                return client
            return mock_publisher_client

        async def failing_handler(task: TaskMessage) -> dict:
            raise ValueError("Processing failed")

        with patch("stss_shared.message_bus._get_servicebus_client") as mock_get_client:
            mock_get_client.side_effect = get_client_side_effect

            worker = AgentWorker("hr", failing_handler, poll_interval=0.1)
            import asyncio

            async def run_and_stop() -> None:
                task_obj = asyncio.create_task(worker.start())
                await asyncio.sleep(0.5)
                await worker.stop()
                await task_obj

            await run_and_stop()

        # Verify the message was dead-lettered
        mock_receiver.dead_letter_message.assert_called_once()


# ---------------------------------------------------------------------------
# 3.7 WorkflowOrchestrator
# ---------------------------------------------------------------------------


class TestWorkflowOrchestrator:
    """WorkflowOrchestrator should fan out tasks and collect results."""

    @pytest.mark.asyncio
    async def test_fan_out_returns_results(self) -> None:
        """fan_out should publish tasks and collect replies."""
        import json

        # Mock publisher
        mock_sender = AsyncMock()
        mock_publisher_client = AsyncMock()
        # get_topic_sender is synchronous in the Azure SDK
        mock_publisher_client.get_topic_sender = MagicMock(return_value=mock_sender)

        # Create reply messages for the session consumer
        hr_reply = _make_task(
            source="hr",
            target="supervisor",
            message_type="reply",
            payload={"content": "HR policy: 20 days PTO"},
        )
        research_reply = _make_task(
            source="research",
            target="supervisor",
            message_type="reply",
            payload={"content": "Research: industry average is 15 days"},
        )

        hr_sb_msg = MagicMock()
        hr_sb_msg.body = json.dumps(hr_reply.to_dict())
        research_sb_msg = MagicMock()
        research_sb_msg.body = json.dumps(research_reply.to_dict())

        # Mock session receiver
        mock_receiver = sb_receiver("test-session")
        mock_receiver.receive_messages.side_effect = [
            [hr_sb_msg, research_sb_msg],
            [],
        ]

        # Mock Service Bus client for consumer
        mock_consumer_client = sb_consumer_client(mock_receiver)

        call_count = 0

        def get_client_side_effect(*args: object, **kwargs: object) -> object:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return mock_publisher_client
            return mock_consumer_client

        with patch("stss_shared.message_bus._get_servicebus_client") as mock_get_client:
            mock_get_client.side_effect = get_client_side_effect

            orchestrator = WorkflowOrchestrator()
            result = await orchestrator.fan_out(
                prompt="What is the PTO policy?",
                targets=["hr", "research"],
                caller_oid="user-123",
                caller_groups=["HR"],
                bearer_token="test-token",
            )

        # Verify results
        assert "hr" in result["results"]
        assert "research" in result["results"]
        assert result["results"]["hr"] == "HR policy: 20 days PTO"
        assert result["results"]["research"] == "Research: industry average is 15 days"
        assert result["errors"] == {}

        # Verify two messages were published
        assert mock_sender.send_messages.call_count == 2

    @pytest.mark.asyncio
    async def test_fan_out_returns_errors_when_no_servicebus(self) -> None:
        """fan_out should return errors if Service Bus is not configured."""
        import os

        os.environ["SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE"] = ""
        os.environ["SERVICE_BUS_CONNECTION_STRING"] = ""
        from stss_shared.config import get_settings

        get_settings.cache_clear()

        orchestrator = WorkflowOrchestrator()
        result = await orchestrator.fan_out(
            prompt="Test",
            targets=["hr", "research"],
        )

        assert "hr" in result["errors"]
        assert "research" in result["errors"]
        assert "Service Bus not configured" in result["errors"]["hr"]

    @pytest.mark.asyncio
    async def test_fan_out_handles_timeout(self) -> None:
        """fan_out should return errors for targets that don't respond in time."""
        import asyncio

        mock_sender = AsyncMock()
        mock_publisher_client = AsyncMock()
        mock_publisher_client.get_topic_sender = MagicMock(return_value=mock_sender)

        # Session consumer returns None (session not available)
        mock_consumer_client = AsyncMock()
        # First call: no session available. Second call raises CancelledError
        # (not Exception) to break out of the 120s polling loop.
        mock_consumer_client.get_subscription_receiver = MagicMock(
            side_effect=[no_session_receiver(), asyncio.CancelledError()]
        )

        call_count = 0

        def get_client_side_effect(*args: object, **kwargs: object) -> object:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return mock_publisher_client
            return mock_consumer_client

        with patch("stss_shared.message_bus._get_servicebus_client") as mock_get_client:
            mock_get_client.side_effect = get_client_side_effect

            orchestrator = WorkflowOrchestrator()
            with pytest.raises(asyncio.CancelledError):
                await orchestrator.fan_out(
                    prompt="Test",
                    targets=["hr", "research"],
                )


class TestServiceBusCredential:
    """The aio ServiceBusClient awaits credential.get_token(): the credential must be async."""

    @pytest.mark.asyncio
    async def test_managed_identity_client_gets_async_credential(self) -> None:
        import os

        from azure.core.credentials import AccessToken
        from stss_shared.config import get_settings
        from stss_shared.message_bus import _get_servicebus_client

        os.environ["SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE"] = "sb-test.servicebus.windows.net"
        get_settings.cache_clear()
        sync_cred = MagicMock()
        sync_cred.get_token.return_value = AccessToken("sb-token", 0)

        with (
            patch("stss_shared.azure_auth._credential", sync_cred),
            patch("stss_shared.message_bus.ServiceBusClient") as client_cls,
        ):
            _get_servicebus_client()
            # The adapter resolves the process-wide credential on each call.
            credential = client_cls.call_args.kwargs["credential"]
            token = await credential.get_token("https://servicebus.azure.net/.default")
        assert token.token == "sb-token"
        sync_cred.get_token.assert_called_once_with("https://servicebus.azure.net/.default")
