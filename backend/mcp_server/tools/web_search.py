"""`web_search` MCP tool — Grounding with Bing Search through an Azure AI Foundry agent.

The Bing Search v7 API was retired in August 2025. Its replacement is a tool of
a Foundry agent: the agent searches Bing and answers with URL citations.
Terraform (infra/modules/web_search) creates the Foundry project, the model
deployment, the Bing resource and its project connection, and gives the MCP
identity a custom role limited to agents/threads/runs. The agent itself is a
data-plane object, so it is created here on first use (found again by name)
and replaced if its model or Bing connection no longer match the settings.

Each search runs in a new thread that is deleted afterwards, so user prompts
are not kept in the project. Auth is the MCP managed identity (no key).

Every query goes through the outbound check first (outbound_check.py, plan
layer L4): a blocked query is never sent to Bing.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from azure.ai.agents.aio import AgentsClient
from azure.ai.agents.models import (
    AgentThreadCreationOptions,
    BingGroundingTool,
    ListSortOrder,
    ThreadMessageOptions,
)
from stss_kill_switch import enforce
from stss_shared.azure_auth import async_credential
from stss_shared.config import get_settings
from stss_shared.telemetry import security_event

from . import outbound_check

logger = logging.getLogger(__name__)

SCHEMA: dict[str, Any] = {
    "name": "web_search",
    "description": "Search the public web (Bing) and return a cited answer.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query."},
            "count": {"type": "integer", "default": 5},
        },
        "required": ["query"],
    },
}

AGENT_NAME = "stss-pilot-web-search"
# Bing results per search; fixed in the agent's tool definition.
RESULT_COUNT = 5
INSTRUCTIONS = (
    "You search the public web with Bing. For every request, search for the "
    "user's query and answer concisely using only the search results. Cite "
    "your sources. If the results do not answer the query, say so."
)

_agent_id: str | None = None
_agent_lock = asyncio.Lock()


class WebSearchError(RuntimeError):
    """The search could not be run (configuration or a failed agent run)."""


def _matches(agent: Any, model: str, connection_id: str) -> bool:
    """The agent runs the configured model with the configured Bing connection."""
    return (
        agent.name == AGENT_NAME
        and agent.model == model
        and connection_id in json.dumps(agent.as_dict())
    )


async def _agent_id_for(client: AgentsClient) -> str:
    """ID of the web search agent: reuse a matching one, else (re)create it."""
    global _agent_id
    async with _agent_lock:
        if _agent_id:
            return _agent_id
        s = get_settings()
        async for agent in client.list_agents(limit=100):
            if agent.name != AGENT_NAME:
                continue
            if _matches(agent, s.web_search_agent_model, s.bing_connection_id):
                _agent_id = agent.id
                return _agent_id
            # Stale definition (model or connection changed): replace it.
            await client.delete_agent(agent.id)
        bing = BingGroundingTool(connection_id=s.bing_connection_id, count=RESULT_COUNT)
        agent = await client.create_agent(
            model=s.web_search_agent_model,
            name=AGENT_NAME,
            instructions=INSTRUCTIONS,
            tools=bing.definitions,
        )
        logger.info("Created web search agent %s (%s)", agent.id, s.web_search_agent_model)
        _agent_id = agent.id
        return _agent_id


async def _search(client: AgentsClient, query: str) -> dict[str, Any]:
    agent_id = await _agent_id_for(client)
    run = await client.create_thread_and_process_run(
        agent_id=agent_id,
        thread=AgentThreadCreationOptions(
            messages=[ThreadMessageOptions(role="user", content=query)]
        ),
    )
    try:
        if run.status != "completed":
            raise WebSearchError(f"web search run {run.status}: {run.last_error}")
        answer, sources = "", []
        async for message in client.messages.list(
            thread_id=run.thread_id, order=ListSortOrder.DESCENDING
        ):
            if message.role != "assistant":
                continue
            answer = "\n".join(t.text.value for t in message.text_messages)
            sources = [
                {"name": a.url_citation.title, "url": a.url_citation.url}
                for a in message.url_citation_annotations
            ]
            break
    finally:
        # The thread holds the user's query: do not keep it.
        await client.threads.delete(run.thread_id)
    return {"answer": answer, "sources": sources}


async def run(arguments: dict[str, Any], caller_oid: str = "") -> dict[str, Any]:
    s = get_settings()
    if not (s.foundry_project_endpoint and s.bing_connection_id):
        raise WebSearchError(
            "web search is not configured (FOUNDRY_PROJECT_ENDPOINT, BING_CONNECTION_ID)"
        )
    query = str(arguments["query"])
    # L4: nothing that looks internal leaves the tenant. The event carries the
    # rule, never the query (it may hold the very data being stopped).
    verdict = await outbound_check.check(query)
    if not verdict.allowed:
        security_event(
            "outbound_blocked",
            f"Web search query blocked ({verdict.rule})",
            caller_oid=caller_oid,
            tool="web_search",
            rule=verdict.rule,
            query_length=len(query),
        )
        return {"error": outbound_check.BLOCKED_MESSAGE, "blocked": True}
    # Kill switch: the model the web search agent runs on.
    await enforce("mcp.web_search", model=s.web_search_agent_model)

    # The process-wide credential (azure_auth), not one per search: a new
    # credential has an empty token cache, so every search fetched a token.
    async with AgentsClient(
        endpoint=s.foundry_project_endpoint, credential=async_credential()
    ) as client:
        found = await _search(client, query)

    return found
