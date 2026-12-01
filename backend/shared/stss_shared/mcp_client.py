"""Thin MCP client used by specialist agents to call tools on the MCP server.

Supports OBO token exchange for agent-to-MCP authentication.
"""

from __future__ import annotations

from typing import Any

import httpx
from stss_kill_switch import enforce, this_agent

from . import eval_tracing
from .obo import exchange_token, get_obo_scope_for_agent
from .telemetry import get_tracer


class McpClient:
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

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        return headers

    async def list_tools(self) -> list[dict[str, Any]]:
        token = await self._get_token()
        headers = self._headers()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(f"{self._base_url}/tools", headers=headers)
            resp.raise_for_status()
            return resp.json()["tools"]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], caller_groups: list[str] | None = None
    ) -> dict[str, Any]:
        # Kill switch: this agent, or the route to the tool ("*" when unknown).
        agent = this_agent()
        await enforce("mcp_client", agent=agent, route=f"{agent or '*'}:{name}")
        token = await self._get_token()
        headers = self._headers()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        payload = {"name": name, "arguments": arguments, "caller_groups": caller_groups or []}
        # The agent's view of the tool call, for the eval platform: the tool,
        # its arguments and its result (redacted; never in App Insights).
        with get_tracer("mcp-client").start_as_current_span(f"tool.{name}") as span:
            eval_tracing.mark(span, eval_tracing.TOOL, name=name)
            eval_tracing.set_tool_call(span, name, arguments)
            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.post(
                    f"{self._base_url}/tools/call", json=payload, headers=headers
                )
                resp.raise_for_status()
                result = resp.json()
            eval_tracing.set_output(span, result)
            return result
