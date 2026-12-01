"""Tests for message-bus trace propagation, token verification and delegation policy.

Covers:
  - Publisher injects the W3C trace context into application properties
  - Consumers extract it (including the bytes keys the SDK returns)
  - AgentWorker verifies the bearer token and replaces caller identity with it
  - AgentWorker and WorkflowOrchestrator enforce the delegation policy
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from stss_shared.message_bus import (
    AgentWorker,
    MessageBusPublisher,
    TaskMessage,
    WorkflowOrchestrator,
    _trace_context,
)
from jose import jwt
from opentelemetry import trace
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from tests.sb_mocks import sb_consumer_client, sb_receiver

TRACE_ID = 0x0AF7651916CD43DD8448EB211C80319C
SPAN_ID = 0x00F067AA0BA902B7


@pytest.fixture(autouse=True)
def _setup_env(clean_env: None) -> None:  # noqa: ARG001
    os.environ["SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE"] = "test-namespace.servicebus.windows.net"
    os.environ["SERVICE_BUS_TOPIC_NAME"] = "agent-tasks"
    from stss_shared.config import get_settings

    get_settings.cache_clear()


def _set_policy(value: str) -> None:
    from stss_shared.config import get_settings

    os.environ["DELEGATION_POLICY"] = value
    get_settings.cache_clear()


def _dev_token(**claims: object) -> str:
    """A JWT accepted without signature checks because AZURE_TENANT_ID is empty."""
    return jwt.encode(
        {"sub": "user-1", "oid": "user-1", "groups": ["HR"], "scp": "tool_access", **claims}, "dev"
    )


def _request(payload: dict[str, Any], **fields: Any) -> TaskMessage:
    return TaskMessage(
        task_id="task-1",
        session_id="session-1",
        source="supervisor",
        target="hr",
        message_type="request",
        payload=payload,
        **fields,
    )


async def _run_worker(
    handler: Any, task: TaskMessage, enqueued: datetime | None = None
) -> tuple[AsyncMock, AsyncMock]:
    """Run an 'hr' AgentWorker over one message; return (receiver, reply sender)."""
    sb_msg = MagicMock()
    sb_msg.body = json.dumps(task.to_dict())
    sb_msg.application_properties = {}
    sb_msg.enqueued_time_utc = enqueued or datetime.now(UTC)

    receiver = sb_receiver(task.session_id)
    receiver.receive_messages.side_effect = [[sb_msg], []]

    sender = AsyncMock()
    publisher_client = AsyncMock()
    publisher_client.get_topic_sender = MagicMock(return_value=sender)

    calls = 0

    def get_client(*_args: object, **_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            client = sb_consumer_client(receiver)
            return client
        return publisher_client

    with patch("stss_shared.message_bus._get_servicebus_client", side_effect=get_client):
        worker = AgentWorker("hr", handler, poll_interval=0.1)
        running = asyncio.create_task(worker.start())
        await asyncio.sleep(0.5)
        await worker.stop()
        await running
    return receiver, sender


def _sent_payload(sender: AsyncMock) -> dict[str, Any]:
    return json.loads(str(sender.send_messages.call_args[0][0]))["payload"]


class TestTracePropagation:
    @pytest.mark.asyncio
    async def test_publish_injects_traceparent(self) -> None:
        sender = AsyncMock()
        client = AsyncMock()
        client.get_topic_sender = MagicMock(return_value=sender)
        parent = SpanContext(TRACE_ID, SPAN_ID, is_remote=False, trace_flags=TraceFlags(1))

        with patch("stss_shared.message_bus._get_servicebus_client", return_value=client):
            with trace.use_span(NonRecordingSpan(parent)):
                async with MessageBusPublisher() as publisher:
                    await publisher.publish(_request({"prompt": "hi"}))

        props = sender.send_messages.call_args[0][0].application_properties
        assert props["traceparent"].startswith(f"00-{TRACE_ID:032x}-")
        # Routing properties used by the subscription filters are preserved.
        assert props["target"] == "hr"
        assert props["message_type"] == "request"

    def test_trace_context_extracted_from_bytes_properties(self) -> None:
        sb_msg = MagicMock()
        sb_msg.application_properties = {
            b"traceparent": f"00-{TRACE_ID:032x}-{SPAN_ID:016x}-01".encode(),
            b"target": b"hr",
        }
        span_context = trace.get_current_span(_trace_context(sb_msg)).get_span_context()
        assert span_context.trace_id == TRACE_ID
        assert span_context.span_id == SPAN_ID

    def test_trace_context_without_properties_is_empty(self) -> None:
        sb_msg = MagicMock()
        sb_msg.application_properties = None
        span_context = trace.get_current_span(_trace_context(sb_msg)).get_span_context()
        assert not span_context.is_valid


class TestWorkerTokenVerification:
    @pytest.mark.asyncio
    async def test_identity_comes_from_token_not_message_body(self) -> None:
        seen: dict[str, Any] = {}

        async def handler(task: TaskMessage) -> dict:
            seen["oid"] = task.caller_oid
            seen["groups"] = task.caller_groups
            return {"content": "ok"}

        task = _request(
            {"prompt": "hi", "mcp_token": {"plain": _dev_token(oid="real-user", groups=["HR"])}},
            caller_oid="forged-user",
            caller_groups=["Admins"],
        )
        receiver, _ = await _run_worker(handler, task)

        assert seen == {"oid": "real-user", "groups": ["HR"]}
        receiver.complete_message.assert_called_once()

    @pytest.mark.asyncio
    async def test_missing_token_is_rejected(self) -> None:
        handler = AsyncMock(return_value={"content": "should not run"})

        receiver, sender = await _run_worker(handler, _request({"prompt": "hi"}))

        handler.assert_not_called()
        receiver.dead_letter_message.assert_called_once()
        assert receiver.dead_letter_message.call_args.kwargs["reason"] == "Unauthorized"
        # The supervisor gets an error reply instead of waiting for a timeout.
        assert _sent_payload(sender)["error"].startswith("Unauthorized: Missing task token")

    @pytest.mark.asyncio
    async def test_malformed_token_is_rejected(self) -> None:
        handler = AsyncMock(return_value={"content": "should not run"})

        receiver, sender = await _run_worker(
            handler, _request({"prompt": "hi", "mcp_token": {"plain": "not-a-jwt"}})
        )

        handler.assert_not_called()
        receiver.dead_letter_message.assert_called_once()
        assert _sent_payload(sender)["error"].startswith("Unauthorized: Invalid token")


class TestWorkerDelegationPolicy:
    @pytest.mark.asyncio
    async def test_caller_outside_allowed_groups_is_rejected(self) -> None:
        _set_policy('{"hr": ["hr-group"], "research": []}')
        handler = AsyncMock(return_value={"content": "should not run"})

        receiver, sender = await _run_worker(
            handler,
            _request({"prompt": "hi", "mcp_token": {"plain": _dev_token(groups=["other"])}}),
        )

        handler.assert_not_called()
        receiver.dead_letter_message.assert_called_once()
        assert "not in a group" in _sent_payload(sender)["error"]

    @pytest.mark.asyncio
    async def test_caller_in_allowed_group_is_processed(self) -> None:
        _set_policy('{"hr": ["hr-group"], "research": []}')
        handler = AsyncMock(return_value={"content": "ok"})

        receiver, sender = await _run_worker(
            handler,
            _request({"prompt": "hi", "mcp_token": {"plain": _dev_token(groups=["hr-group"])}}),
        )

        handler.assert_called_once()
        receiver.complete_message.assert_called_once()
        assert _sent_payload(sender) == {"content": "ok"}


class TestOrchestratorDelegationPolicy:
    @pytest.mark.asyncio
    async def test_each_target_gets_its_own_question(self) -> None:
        _set_policy('{"hr": []}')

        sender = AsyncMock()
        publisher_client = AsyncMock()
        publisher_client.get_topic_sender = MagicMock(return_value=sender)
        reply = TaskMessage(
            task_id="reply-1",
            session_id="s",
            source="hr",
            target="supervisor",
            message_type="reply",
            payload={"content": "HR answer"},
        )
        reply_msg = MagicMock()
        reply_msg.body = json.dumps(reply.to_dict())
        receiver = sb_receiver("s")
        receiver.receive_messages.side_effect = [[reply_msg], []]
        consumer_client = sb_consumer_client(receiver)

        with patch(
            "stss_shared.message_bus._get_servicebus_client",
            side_effect=[publisher_client, consumer_client],
        ):
            await WorkflowOrchestrator().fan_out(
                prompt="and part-timers?",
                targets=["hr"],
                bearer_token=_dev_token(),
                prompts={"hr": "What is the PTO policy for part-timers?"},
            )

        published = json.loads(str(sender.send_messages.call_args[0][0]))
        assert published["payload"]["prompt"] == "What is the PTO policy for part-timers?"

    @pytest.mark.asyncio
    async def test_denied_target_is_not_published(self) -> None:
        _set_policy('{"hr": []}')  # research not allowed

        sender = AsyncMock()
        publisher_client = AsyncMock()
        publisher_client.get_topic_sender = MagicMock(return_value=sender)

        reply = TaskMessage(
            task_id="reply-1",
            session_id="s",
            source="hr",
            target="supervisor",
            message_type="reply",
            payload={"content": "HR answer"},
        )
        reply_msg = MagicMock()
        reply_msg.body = json.dumps(reply.to_dict())
        receiver = sb_receiver("s")
        receiver.receive_messages.side_effect = [[reply_msg], []]
        consumer_client = sb_consumer_client(receiver)

        with patch(
            "stss_shared.message_bus._get_servicebus_client",
            side_effect=[publisher_client, consumer_client],
        ):
            result = await WorkflowOrchestrator().fan_out(
                prompt="hi", targets=["hr", "research"], bearer_token=_dev_token()
            )

        assert sender.send_messages.call_count == 1
        published = json.loads(str(sender.send_messages.call_args[0][0]))
        assert published["target"] == "hr"
        # Caller identity travels only inside the (sealed) MCP token.
        assert set(published["payload"]) == {"prompt", "mcp_token"}
        assert result["results"] == {"hr": "HR answer"}
        assert result["errors"]["research"].startswith("Not authorized")
        assert result["denied"] == ["research"]
        # HR did not report its documents: unknown, labelled at its maximum.
        assert result["document_groups"] == {"hr": None}

    @pytest.mark.asyncio
    async def test_reply_document_groups_are_collected(self) -> None:
        _set_policy('{"hr": []}')

        publisher_client = AsyncMock()
        publisher_client.get_topic_sender = MagicMock(return_value=AsyncMock())
        reply = TaskMessage(
            task_id="reply-1",
            session_id="s",
            source="hr",
            target="supervisor",
            message_type="reply",
            payload={"content": "HR answer", "document_groups": ["grp-a", "public"]},
        )
        reply_msg = MagicMock()
        reply_msg.body = json.dumps(reply.to_dict())
        receiver = sb_receiver("s")
        receiver.receive_messages.side_effect = [[reply_msg], []]

        with patch(
            "stss_shared.message_bus._get_servicebus_client",
            side_effect=[publisher_client, sb_consumer_client(receiver)],
        ):
            result = await WorkflowOrchestrator().fan_out(
                prompt="hi", targets=["hr"], bearer_token=_dev_token()
            )

        assert result["document_groups"] == {"hr": ["grp-a", "public"]}

    @pytest.mark.asyncio
    async def test_all_targets_denied_publishes_nothing(self) -> None:
        _set_policy("{}")

        with patch("stss_shared.message_bus._get_servicebus_client") as get_client:
            result = await WorkflowOrchestrator().fan_out(prompt="hi", targets=["hr"])

        get_client.assert_not_called()
        assert result["results"] == {}
        assert result["errors"]["hr"].startswith("Not authorized")
        assert result["denied"] == ["hr"]


class TestWorkerTokenRules:
    @pytest.mark.asyncio
    async def test_app_only_token_is_rejected(self) -> None:
        """The task token must be a delegated (user) token, not an app token."""
        handler = AsyncMock(return_value={"content": "should not run"})
        app_token = jwt.encode({"sub": "app", "oid": "app", "roles": ["Agent"]}, "dev")

        receiver, sender = await _run_worker(
            handler, _request({"prompt": "hi", "mcp_token": {"plain": app_token}})
        )

        handler.assert_not_called()
        assert "delegated user token" in _sent_payload(sender)["error"]

    @pytest.mark.asyncio
    async def test_handler_receives_unsealed_token(self) -> None:
        token = _dev_token()
        seen: dict[str, str] = {}

        async def handler(task: TaskMessage) -> dict:
            seen["token"] = task.mcp_token
            return {"content": "ok"}

        await _run_worker(handler, _request({"prompt": "hi", "mcp_token": {"plain": token}}))

        assert seen["token"] == token

    @pytest.mark.asyncio
    async def test_stale_task_is_dropped(self) -> None:
        handler = AsyncMock(return_value={"content": "should not run"})
        old = datetime.now(UTC) - timedelta(minutes=10)

        receiver, sender = await _run_worker(
            handler, _request({"prompt": "hi", "mcp_token": {"plain": _dev_token()}}), old
        )

        handler.assert_not_called()
        # Removed, not dead-lettered: an expired task is not worth keeping.
        receiver.complete_message.assert_called_once()
        receiver.dead_letter_message.assert_not_called()
        assert "expired" in _sent_payload(sender)["error"]


class TestOrchestratorTokenHandling:
    def _clients(self, sender: AsyncMock) -> list[AsyncMock]:
        publisher_client = AsyncMock()
        publisher_client.get_topic_sender = MagicMock(return_value=sender)
        receiver = sb_receiver("s")
        receiver.receive_messages.side_effect = [[]] * 50
        consumer_client = sb_consumer_client(receiver)
        return [publisher_client, consumer_client]

    @pytest.mark.asyncio
    async def test_user_token_is_never_published(self) -> None:
        user_token = _dev_token(oid="user-1")
        sender = AsyncMock()
        sealed = {"alg": "RSA-OAEP-256+A256GCM", "ciphertext": "opaque"}

        with (
            patch(
                "stss_shared.message_bus._get_servicebus_client", side_effect=self._clients(sender)
            ),
            patch("stss_shared.message_bus.exchange_token", AsyncMock(return_value="mcp-token")),
            patch("stss_shared.message_bus.seal", AsyncMock(return_value=sealed)) as seal_mock,
            patch("stss_shared.message_bus.timedelta", side_effect=lambda **_: timedelta(0)),
        ):
            await WorkflowOrchestrator().fan_out(
                prompt="hi", targets=["hr"], bearer_token=user_token
            )

        # The MCP token (not the user token) is sealed for the target specialist.
        seal_mock.assert_awaited_once_with("mcp-token", "hr")
        body = str(sender.send_messages.call_args[0][0])
        assert user_token not in body
        assert "mcp-token" not in body
        assert json.loads(body)["payload"]["mcp_token"] == sealed

    @pytest.mark.asyncio
    async def test_given_mcp_token_is_sealed_without_a_new_exchange(self) -> None:
        """The inbox worker passes the MCP token obtained at intake: no second OBO."""
        sender = AsyncMock()
        sealed = {"alg": "RSA-OAEP-256+A256GCM", "ciphertext": "opaque"}
        exchange = AsyncMock(return_value="other-token")

        with (
            patch(
                "stss_shared.message_bus._get_servicebus_client", side_effect=self._clients(sender)
            ),
            patch("stss_shared.message_bus.exchange_token", exchange),
            patch("stss_shared.message_bus.seal", AsyncMock(return_value=sealed)) as seal_mock,
            patch("stss_shared.message_bus.timedelta", side_effect=lambda **_: timedelta(0)),
        ):
            await WorkflowOrchestrator().fan_out(
                prompt="hi", targets=["hr"], mcp_token="intake-mcp-token"
            )

        exchange.assert_not_awaited()
        seal_mock.assert_awaited_once_with("intake-mcp-token", "hr")
        assert "intake-mcp-token" not in str(sender.send_messages.call_args[0][0])

    @pytest.mark.asyncio
    async def test_failed_exchange_publishes_nothing(self) -> None:
        from stss_shared.obo import OboError

        with (
            patch("stss_shared.message_bus._get_servicebus_client") as get_client,
            patch(
                "stss_shared.message_bus.exchange_token",
                AsyncMock(side_effect=OboError("AADSTS50013")),
            ),
        ):
            result = await WorkflowOrchestrator().fan_out(
                prompt="hi", targets=["hr"], bearer_token=_dev_token()
            )

        get_client.assert_not_called()
        assert result["errors"]["hr"].startswith("Token exchange failed")

    @pytest.mark.asyncio
    async def test_failed_sealing_skips_that_target(self) -> None:
        from stss_shared.task_token import TaskTokenError

        with (
            patch("stss_shared.message_bus._get_servicebus_client") as get_client,
            patch(
                "stss_shared.message_bus.seal",
                AsyncMock(side_effect=TaskTokenError("No task token key configured for 'hr'")),
            ),
        ):
            result = await WorkflowOrchestrator().fan_out(
                prompt="hi", targets=["hr"], bearer_token=_dev_token()
            )

        get_client.assert_not_called()
        assert result["errors"]["hr"].startswith("Token sealing failed")


class TestErrorLogging:
    """Specialist failures are logged: the user only sees a generic reply."""

    @pytest.mark.asyncio
    async def test_worker_logs_handler_error(self, caplog: pytest.LogCaptureFixture) -> None:
        handler = AsyncMock(return_value={"error": "Search 404: index 'hr-docs' not found"})

        with caplog.at_level(logging.WARNING, logger="stss_shared.message_bus"):
            await _run_worker(
                handler, _request({"prompt": "hi", "mcp_token": {"plain": _dev_token()}})
            )

        assert "hr: task task-1 failed: Search 404" in caplog.text

    @pytest.mark.asyncio
    async def test_orchestrator_logs_each_error(self, caplog: pytest.LogCaptureFixture) -> None:
        from stss_shared.obo import OboError

        with (
            caplog.at_level(logging.WARNING, logger="stss_shared.message_bus"),
            patch("stss_shared.message_bus._get_servicebus_client"),
            patch(
                "stss_shared.message_bus.exchange_token",
                AsyncMock(side_effect=OboError("AADSTS50013")),
            ),
        ):
            await WorkflowOrchestrator().fan_out(
                prompt="hi", targets=["hr"], caller_oid="user-1", bearer_token=_dev_token()
            )

        assert "Specialist hr failed" in caplog.text
        assert "caller user-1" in caplog.text
        assert "AADSTS50013" in caplog.text


class TestWorkerObservability:
    """Task outcomes are metrics; refused tasks are security events (Sentinel)."""

    @pytest.mark.asyncio
    async def test_tampered_task_token_is_a_security_event(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        handler = AsyncMock(return_value={"content": "should not run"})
        tampered = {"alg": "RSA-OAEP-256+A256GCM", "wrapped_key": "x", "nonce": "x"}

        with (
            caplog.at_level(logging.WARNING, logger="stss.security"),
            patch("stss_shared.message_bus.record_task") as record_task,
        ):
            await _run_worker(handler, _request({"prompt": "hi", "mcp_token": tampered}))

        events = [r for r in caplog.records if getattr(r, "event_type", "")]
        assert [r.event_type for r in events] == ["task_token_invalid"]
        assert events[0].levelno == logging.ERROR
        assert record_task.call_args.args[0] == "unauthorized"

    @pytest.mark.asyncio
    async def test_successful_task_records_outcome(self) -> None:
        handler = AsyncMock(return_value={"content": "ok"})

        with patch("stss_shared.message_bus.record_task") as record_task:
            await _run_worker(
                handler, _request({"prompt": "hi", "mcp_token": {"plain": _dev_token()}})
            )

        outcome, duration_ms, subscription = record_task.call_args.args
        assert (outcome, subscription) == ("success", "hr")
        assert duration_ms >= 0
