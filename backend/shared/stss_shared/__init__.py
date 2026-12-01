"""Shared utilities for STSS Pilot agents and services."""

from .a2a import A2AClient, A2AMessage, A2ATaskRequest, A2ATaskResponse, AgentCard, AgentSkill
from .agent_app import create_agent_app
from .aoai_client import AoaiClient
from .auth import CallerContext, CallerDep, validate_token
from .config import Settings, get_settings
from .content_safety import ModerationResult, ModerationSeverity, moderate_text
from .key_vault import KeyVaultClient
from .mcp_client import McpClient
from .message_bus import (
    AgentWorker,
    MessageBusConsumer,  # Legacy alias — use SessionConsumer for new code
    MessageBusPublisher,
    SessionConsumer,
    TaskMessage,
    WorkflowOrchestrator,
)
from .rate_limiter import check_rate_limit, get_rate_limiter
from .telemetry import add_span_attributes, get_tracer, setup_telemetry

__all__ = [
    "A2AClient",
    "A2AMessage",
    "A2ATaskRequest",
    "A2ATaskResponse",
    "AgentCard",
    "AgentSkill",
    "AgentWorker",
    "AoaiClient",
    "CallerContext",
    "CallerDep",
    "KeyVaultClient",
    "McpClient",
    "MessageBusConsumer",
    "MessageBusPublisher",
    "SessionConsumer",
    "ModerationResult",
    "ModerationSeverity",
    "Settings",
    "TaskMessage",
    "WorkflowOrchestrator",
    "add_span_attributes",
    "check_rate_limit",
    "create_agent_app",
    "get_rate_limiter",
    "get_settings",
    "get_tracer",
    "moderate_text",
    "setup_telemetry",
    "validate_token",
]
