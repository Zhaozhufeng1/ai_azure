"""Shared fixtures for all backend tests.

IMPORTANT: This conftest sets OTEL_SDK_DISABLED=true before any app modules
are imported to prevent OpenTelemetry instrumentation (FastAPIInstrumentor,
HTTPXClientInstrumentor) from causing deadlocks/freezes during tests.
"""

from __future__ import annotations

import os
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

# Disable OpenTelemetry instrumentation globally for all tests.
# Without this, each agent app module import triggers setup_telemetry()
# which calls FastAPIInstrumentor.instrument() and HTTPXClientInstrumentor.instrument().
# When multiple agent apps are imported in the same test run, re-instrumentation
# can cause infinite loops, deadlocks, and VS Code freezes.
os.environ.setdefault("OTEL_SDK_DISABLED", "true")


@pytest.fixture(autouse=True)
def _reset_globals() -> Any:
    """Reset global state between tests.

    Many modules use module-level caches (e.g., _JWKS_CACHE, _bucket, _tracer).
    This fixture ensures each test starts with a clean slate.
    """
    # Reset rate limiter global
    import stss_shared.rate_limiter as _rl_mod

    _rl_mod._bucket = None  # noqa: PLW0602

    # Reset the process-wide credential and the OBO caches
    import stss_shared.azure_auth as _azure_auth_mod
    import stss_shared.obo as _obo_mod

    _azure_auth_mod.reset()
    _obo_mod._token_cache.clear()
    _obo_mod._inflight.clear()

    # Reset JWKS cache
    import stss_shared.auth as _auth_mod

    _auth_mod._JWKS_CACHE = None  # noqa: PLW0602

    # In-process task store (no TASK_STORE_ENDPOINT in tests)
    import stss_shared.task_store as _store_mod

    _store_mod._memory.clear()

    # In-process conversation history, and the cached label configuration
    import stss_shared.conversation_store as _history_mod
    import stss_shared.labels as _labels_mod

    _history_mod._memory.clear()
    _labels_mod.reset_cache()

    # The cached agent registry
    import stss_shared.registry as _registry_mod

    _registry_mod.reset_cache()

    # In-process kept ratings (table rows and record blobs)
    import stss_shared.feedback_store as _feedback_mod

    _feedback_mod._rows.clear()
    _feedback_mod._blobs.clear()

    # The outbound check's cached restricted-term list
    import mcp_server.tools.outbound_check as _outbound_mod

    _outbound_mod.reset_cache()

    yield


@pytest.fixture
def clean_env() -> Any:
    """Provide a clean environment with minimal required vars.

    Sets env vars to known values for deterministic tests, then restores
    the original environment after the test.
    """
    original = dict(os.environ)
    os.environ.clear()
    os.environ["AZURE_TENANT_ID"] = ""
    os.environ["AZURE_CLIENT_ID"] = ""
    os.environ["APIM_BASE_URL"] = "http://test-apim:9000"
    os.environ["SERVICE_BUS_CONNECTION_STRING"] = ""
    os.environ["SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE"] = ""
    yield
    os.environ.clear()
    os.environ.update(original)


@pytest.fixture
def mock_httpx_client() -> Any:
    """Fixture that patches httpx.AsyncClient for all tests.

    Usage:
        async with mock_httpx_client as client:
            client.get.return_value = mock_response
    """
    with patch("httpx.AsyncClient", autospec=True) as mock:
        mock_instance = AsyncMock()
        mock.return_value.__aenter__.return_value = mock_instance
        mock.return_value.__aexit__ = AsyncMock()
        yield mock_instance


# ---------------------------------------------------------------------------
# Asynchronous intake: Service Bus between POST /a2a/tasks and the inbox worker
# ---------------------------------------------------------------------------


def user_token(oid: str = "test-oid", groups: list[str] | None = None) -> str:
    """An unsigned delegated user token (accepted without a tenant, as in local dev)."""
    from jose import jwt

    claims = {"sub": oid, "oid": oid, "scp": "tool_access", "groups": groups or []}
    return jwt.encode(claims, "test-secret", algorithm="HS256")


class FakeInbox:
    """Stands in for Service Bus: collects the tasks POST /a2a/tasks queues.

    drain() hands them to a real InboxWorker (authorize, kill switch, handler,
    moderation, task store, turn record), as the deployed worker would.
    """

    def __init__(self) -> None:
        self.messages: list[Any] = []
        # Application properties per task ID: trace context and baggage (turn IDs).
        self.properties: dict[str, dict[str, str]] = {}

    async def drain(self, handler: Any, agent: str = "supervisor") -> None:
        from datetime import UTC, datetime
        from unittest.mock import MagicMock

        from stss_shared.task_intake import InboxWorker

        worker = InboxWorker(handler, agent=agent, subscription="supervisor-inbox")
        while self.messages:
            task = self.messages.pop(0)
            sb_msg = MagicMock()
            sb_msg.enqueued_time_utc = datetime.now(UTC)
            sb_msg.application_properties = self.properties.get(task.task_id, {})
            await worker._process(AsyncMock(), MagicMock(), sb_msg, task)


@pytest.fixture
def inbox(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Service Bus configured, with publishing captured by a FakeInbox."""
    from stss_shared.config import get_settings
    from stss_shared.message_bus import TaskMessage

    monkeypatch.setenv("SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE", "test.servicebus.windows.net")
    get_settings.cache_clear()
    fake = FakeInbox()

    class _Publisher:
        async def __aenter__(self) -> _Publisher:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def publish(self, message: TaskMessage) -> None:
            from opentelemetry.propagate import inject

            # Round-trip through the wire format, as Service Bus would, with the
            # properties MessageBusPublisher adds (traceparent, baggage).
            properties: dict[str, str] = {}
            inject(properties)
            fake.properties[message.task_id] = properties
            fake.messages.append(TaskMessage.from_dict(message.to_dict()))

    monkeypatch.setattr("stss_shared.task_intake.MessageBusPublisher", _Publisher)
    yield fake
    get_settings.cache_clear()


def post_and_answer(
    client: Any,
    inbox: FakeInbox,
    handler: Any,
    *,
    agent: str = "supervisor",
    json: dict[str, Any],
    headers: dict[str, str] | None = None,
) -> tuple[Any, dict[str, Any] | None]:
    """POST /a2a/tasks, let the inbox worker answer, then GET the result.

    Returns (POST response, final task JSON). The task JSON is None when the
    POST was not accepted (not 202).
    """
    import asyncio

    resp = client.post("/a2a/tasks", json=json, headers=headers or {})
    if resp.status_code != 202:
        return resp, None
    asyncio.run(inbox.drain(handler, agent=agent))
    final = client.get(f"/a2a/tasks/{resp.json()['task_id']}", headers=headers or {})
    return resp, final.json()
