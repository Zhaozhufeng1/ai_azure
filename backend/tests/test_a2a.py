"""Tests for A2A protocol models (Phase 2.7).

Tests AgentCard, AgentSkill, A2AMessage, A2ATaskRequest, A2ATaskResponse
serialization and construction.
"""

from __future__ import annotations

from stss_shared.a2a import (
    A2AClient,
    A2AMessage,
    A2ATaskRequest,
    A2ATaskResponse,
    AgentCard,
    AgentSkill,
)


class TestAgentSkill:
    """AgentSkill should store skill metadata."""

    def test_minimal_construction(self) -> None:
        skill = AgentSkill(id="hr-1", name="HR Policy", description="Answers HR questions")
        assert skill.id == "hr-1"
        assert skill.name == "HR Policy"
        assert skill.description == "Answers HR questions"

    def test_serialization(self) -> None:
        skill = AgentSkill(id="research-1", name="Web Research", description="Searches the web")
        data = skill.model_dump()
        assert data["id"] == "research-1"
        assert data["name"] == "Web Research"

    def test_deserialization(self) -> None:
        data = {"id": "mcp-1", "name": "MCP Tools", "description": "Tool execution"}
        skill = AgentSkill(**data)
        assert skill.id == "mcp-1"
        assert skill.name == "MCP Tools"


class TestAgentCard:
    """AgentCard should describe an agent's capabilities."""

    def test_minimal_construction(self) -> None:
        card = AgentCard(
            name="HR Specialist", description="HR policy agent", url="http://localhost:8102"
        )
        assert card.name == "HR Specialist"
        assert card.version == "0.1.0"
        assert card.skills == []

    def test_with_skills(self) -> None:
        card = AgentCard(
            name="Supervisor",
            description="Orchestrates specialists",
            url="http://localhost:8100",
            skills=[
                AgentSkill(id="route", name="Routing", description="Routes to specialists"),
            ],
        )
        assert len(card.skills) == 1
        assert card.skills[0].id == "route"

    def test_serialization_round_trip(self) -> None:
        original = AgentCard(
            name="Research",
            description="Web research agent",
            url="http://localhost:8101",
            version="0.2.0",
            skills=[
                AgentSkill(id="web-search", name="Web Search", description="Search the web"),
            ],
        )
        data = original.model_dump()
        restored = AgentCard(**data)
        assert restored.name == "Research"
        assert restored.version == "0.2.0"
        assert restored.skills[0].id == "web-search"


class TestA2AMessage:
    """A2AMessage should represent a chat message."""

    def test_default_role(self) -> None:
        msg = A2AMessage(content="Hello")
        assert msg.role == "user"
        assert msg.content == "Hello"

    def test_custom_role(self) -> None:
        msg = A2AMessage(role="assistant", content="Hi there")
        assert msg.role == "assistant"


class TestA2ATaskRequest:
    """A2ATaskRequest should wrap a message with task metadata."""

    def test_minimal_construction(self) -> None:
        req = A2ATaskRequest(
            turn_id="turn-1",
            message=A2AMessage(content="What is PTO?"),
        )
        assert req.turn_id == "turn-1"
        assert req.message.content == "What is PTO?"
        assert req.caller_oid is None
        assert req.caller_groups == []

    def test_with_caller_context(self) -> None:
        req = A2ATaskRequest(
            turn_id="turn-2",
            message=A2AMessage(content="Research AI"),
            caller_oid="oid-123",
            caller_groups=["Research"],
        )
        assert req.caller_oid == "oid-123"
        assert req.caller_groups == ["Research"]

    def test_serialization(self) -> None:
        req = A2ATaskRequest(
            turn_id="turn-3",
            message=A2AMessage(content="Hello"),
            caller_oid="oid-456",
        )
        data = req.model_dump()
        assert data["turn_id"] == "turn-3"
        assert data["message"]["content"] == "Hello"
        assert data["caller_oid"] == "oid-456"


class TestA2ATaskResponse:
    """A2ATaskResponse should represent a task result."""

    def test_default_status(self) -> None:
        resp = A2ATaskResponse(task_id="task-1", content="Result here")
        assert resp.status == "completed"

    def test_custom_status(self) -> None:
        resp = A2ATaskResponse(task_id="task-2", status="failed", content="Error occurred")
        assert resp.status == "failed"

    def test_serialization(self) -> None:
        resp = A2ATaskResponse(task_id="task-3", content="Done")
        data = resp.model_dump()
        assert data["task_id"] == "task-3"
        assert data["content"] == "Done"
        assert data["status"] == "completed"


class TestA2AClient:
    """A2AClient should construct with correct URL and token."""

    def test_construction(self) -> None:
        client = A2AClient(base_url="http://localhost:8100")
        assert client._base_url == "http://localhost:8100"
        assert client._token is None
        assert client._target_agent is None

    def test_construction_with_token(self) -> None:
        client = A2AClient(
            base_url="http://localhost:8100",
            bearer_token="test-token",
            target_agent="hr",
        )
        assert client._token == "test-token"
        assert client._target_agent == "hr"

    def test_strips_trailing_slash(self) -> None:
        client = A2AClient(base_url="http://localhost:8100/")
        assert client._base_url == "http://localhost:8100"
