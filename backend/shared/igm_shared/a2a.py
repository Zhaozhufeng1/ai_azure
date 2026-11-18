"""Minimal Agent-to-Agent (A2A) primitives.

Implements a small subset of the A2A protocol: an Agent Card describing a
peer's capabilities, and a client to send task messages to another agent.

Supports OBO (On-Behalf-Of) token exchange for agent-to-agent auth.
"""

from __future__ import annotations

from typing import Any

import httpx
from pydantic import BaseModel

from .obo import exchange_token, get_obo_scope_for_agent


class AgentSkill(BaseModel):
    id: str
    name: str
    description: str


class AgentCard(BaseModel):
    """Published at /.well-known/agent-card.json for discovery."""

    name: str
    description: str
    version: str = "0.1.0"
    url: str
    skills: list[AgentSkill] = []


class A2AMessage(BaseModel):
    role: str = "user"
    content: str


class A2ATaskRequest(BaseModel):
    # The client's ID for this turn (the frontend sends the same value as
    # X-Turn-Id). Optional and informational: the entry agent issues its own
    # task ID (in the 202). A legacy `task_id` in the body is ignored.
    turn_id: str = ""
    message: A2AMessage
    # Propagated caller context for end-to-end identity (ACL trimming).
    caller_oid: str | None = None
    caller_groups: list[str] = []


class A2ATaskResponse(BaseModel):
    task_id: str
    status: str = "completed"
    content: str = ""
    # The memory items of older conversations the answer drew on (opt-in).
    memories: list[str] = []


class A2AClient:
    """Send A2A tasks to a peer agent (optionally via APIM).

    Supports OBO token exchange: if a user token is provided, it will be
    exchanged for a token targeting the peer agent's scope.
    """

    def __init__(
        self,
        base_url: str,
        bearer_token: str | None = None,
        target_agent: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = bearer_token
        self._target_agent = target_agent

    async def _get_token(self) -> str | None:
        """Get the appropriate token, performing OBO exchange if needed."""
        if not self._token or not self._target_agent:
            return self._token

        scope = get_obo_scope_for_agent(self._target_agent)
        if scope is None:
            # Target shares the caller's API registration; the token is valid there.
            return self._token
        # Raises OboError in Azure if the exchange fails; None only in local dev.
        obo_token = await exchange_token(self._token, scope)
        return obo_token or self._token

    async def get_card(self) -> AgentCard:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(f"{self._base_url}/.well-known/agent-card.json")
            resp.raise_for_status()
            return AgentCard(**resp.json())

    async def send_task(self, request: A2ATaskRequest) -> A2ATaskResponse:
        token = await self._get_token()
        headers: dict[str, Any] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(
                f"{self._base_url}/a2a/tasks",
                json=request.model_dump(),
                headers=headers,
            )
            resp.raise_for_status()
            return A2ATaskResponse(**resp.json())
