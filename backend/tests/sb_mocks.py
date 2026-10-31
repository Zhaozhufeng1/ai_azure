"""Service Bus mocks shaped like the real azure-servicebus aio SDK.

- ServiceBusClient.get_subscription_receiver() is synchronous: it only builds
  the receiver. Awaiting it (as an AsyncMock would allow) hides a TypeError.
- Opening the receiver (`__aenter__`) is what locks a session; with no session
  available it raises OperationTimeoutError.
- The session ID lives on `receiver.session.session_id`, not on the receiver.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from azure.servicebus.exceptions import OperationTimeoutError


def sb_receiver(session_id: str = "test-session") -> AsyncMock:
    """An open session receiver for `session_id`."""
    receiver = AsyncMock()
    receiver.session = MagicMock(session_id=session_id)
    return receiver


def no_session_receiver() -> AsyncMock:
    """A receiver whose open fails because no session is available."""
    receiver = AsyncMock()
    receiver.__aenter__.side_effect = OperationTimeoutError(message="No session available")
    return receiver


def sb_consumer_client(*receivers: AsyncMock) -> AsyncMock:
    """A client handing out `receivers` in order, then receivers with no session."""
    pending = list(receivers)

    def get_subscription_receiver(**_kwargs: object) -> AsyncMock:
        return pending.pop(0) if pending else no_session_receiver()

    client = AsyncMock()
    client.get_subscription_receiver = MagicMock(side_effect=get_subscription_receiver)
    return client
