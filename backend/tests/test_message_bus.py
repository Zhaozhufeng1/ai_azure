"""Tests for message bus models and serialization (Phase 2.2).

Tests TaskMessage dataclass construction, to_dict/from_dict round-trip,
and edge cases like empty fields and special characters.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from stss_shared.message_bus import TaskMessage


class TestTaskMessageCreation:
    """TaskMessage should construct correctly with required fields."""

    def test_minimal_creation(self) -> None:
        msg = TaskMessage(
            task_id="task-1",
            session_id="session-1",
            source="supervisor",
            target="hr",
            message_type="request",
            payload={"prompt": "Hello"},
        )
        assert msg.task_id == "task-1"
        assert msg.session_id == "session-1"
        assert msg.source == "supervisor"
        assert msg.target == "hr"
        assert msg.message_type == "request"
        assert msg.payload == {"prompt": "Hello"}
        assert msg.caller_oid == ""
        assert msg.caller_groups == []
        assert msg.parent_task_id == ""

    def test_timestamp_is_set_automatically(self) -> None:
        msg = TaskMessage(
            task_id="t1",
            session_id="s1",
            source="supervisor",
            target="hr",
            message_type="request",
            payload={},
        )
        # Should be a valid ISO format timestamp
        parsed = datetime.fromisoformat(msg.timestamp)
        assert parsed.tzinfo is not None  # Should be timezone-aware

    def test_full_creation(self) -> None:
        msg = TaskMessage(
            task_id="task-2",
            session_id="session-2",
            source="hr",
            target="supervisor",
            message_type="reply",
            payload={"content": "Here is the PTO policy..."},
            caller_oid="user-oid-123",
            caller_groups=["HR", "Employee"],
            parent_task_id="parent-1",
            timestamp="2024-01-01T00:00:00+00:00",
        )
        assert msg.caller_oid == "user-oid-123"
        assert msg.caller_groups == ["HR", "Employee"]
        assert msg.parent_task_id == "parent-1"
        assert msg.timestamp == "2024-01-01T00:00:00+00:00"


class TestTaskMessageSerialization:
    """TaskMessage should round-trip through to_dict/from_dict."""

    def test_round_trip_minimal(self) -> None:
        original = TaskMessage(
            task_id="t1",
            session_id="s1",
            source="supervisor",
            target="hr",
            message_type="request",
            payload={"prompt": "Hello"},
        )
        data = original.to_dict()
        restored = TaskMessage.from_dict(data)
        assert restored.task_id == original.task_id
        assert restored.session_id == original.session_id
        assert restored.source == original.source
        assert restored.target == original.target
        assert restored.message_type == original.message_type
        assert restored.payload == original.payload
        assert restored.caller_oid == original.caller_oid
        assert restored.caller_groups == original.caller_groups
        assert restored.parent_task_id == original.parent_task_id
        assert restored.timestamp == original.timestamp

    def test_round_trip_full(self) -> None:
        original = TaskMessage(
            task_id="task-full",
            session_id="session-full",
            source="research",
            target="supervisor",
            message_type="reply",
            payload={"content": "Research results here", "sources": ["url1", "url2"]},
            caller_oid="oid-456",
            caller_groups=["Research", "Admin"],
            parent_task_id="parent-xyz",
            timestamp="2024-06-15T10:30:00+00:00",
        )
        data = original.to_dict()
        restored = TaskMessage.from_dict(data)
        assert restored.task_id == "task-full"
        assert restored.payload["sources"] == ["url1", "url2"]
        assert restored.caller_groups == ["Research", "Admin"]

    def test_round_trip_with_empty_payload(self) -> None:
        original = TaskMessage(
            task_id="t-empty",
            session_id="s-empty",
            source="supervisor",
            target="mcp",
            message_type="request",
            payload={},
        )
        data = original.to_dict()
        restored = TaskMessage.from_dict(data)
        assert restored.payload == {}

    def test_round_trip_with_special_characters(self) -> None:
        original = TaskMessage(
            task_id="t-special",
            session_id="s-special",
            source="supervisor",
            target="hr",
            message_type="request",
            payload={"text": "Hello\nWorld\tTab", "emoji": "🚀"},
        )
        data = original.to_dict()
        restored = TaskMessage.from_dict(data)
        assert restored.payload["text"] == "Hello\nWorld\tTab"
        assert restored.payload["emoji"] == "🚀"

    def test_json_serializable(self) -> None:
        """to_dict() output should be JSON-serializable."""
        original = TaskMessage(
            task_id="t-json",
            session_id="s-json",
            source="supervisor",
            target="hr",
            message_type="request",
            payload={"key": "value"},
        )
        json_str = json.dumps(original.to_dict())
        parsed = json.loads(json_str)
        assert parsed["task_id"] == "t-json"
        assert parsed["payload"]["key"] == "value"

    def test_from_dict_with_extra_fields(self) -> None:
        """from_dict should ignore extra fields gracefully."""
        data = {
            "task_id": "t1",
            "session_id": "s1",
            "source": "supervisor",
            "target": "hr",
            "message_type": "request",
            "payload": {},
            "extra_field": "should be ignored",
            "unknown": {"nested": True},
        }
        msg = TaskMessage.from_dict(data)
        assert msg.task_id == "t1"
        assert not hasattr(msg, "extra_field")  # noqa: E1101

    def test_timestamp_default_is_utc(self) -> None:
        """Default timestamp should be in UTC."""
        msg = TaskMessage(
            task_id="t-utc",
            session_id="s-utc",
            source="supervisor",
            target="hr",
            message_type="request",
            payload={},
        )
        parsed = datetime.fromisoformat(msg.timestamp)
        # Should end with +00:00 or Z
        assert parsed.tzinfo == UTC or str(parsed.tzinfo) == "UTC"
