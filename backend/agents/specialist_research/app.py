"""Research specialist agent: answers using the MCP `web_search` tool.

Processes tasks from the message bus (Service Bus subscription).
Bus tasks carry an MCP token the supervisor obtained by OBO; the HTTP A2A
endpoint exchanges the caller's token itself.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from igm_shared.a2a import AgentCard, AgentSkill
from igm_shared.agent_app import create_agent_app
from igm_shared.aoai_client import AoaiClient
from igm_shared.auth import CallerContext
from igm_shared.config import get_settings
from igm_shared.mcp_client import McpClient
from igm_shared.message_bus import AgentWorker, TaskMessage
from igm_shared.telemetry import get_tracer

settings = get_settings()
tracer = get_tracer("specialist-research")

CARD = AgentCard(
    name="specialist-research",
    description="Answers public-information questions using web search.",
    url="/",
    skills=[AgentSkill(id="web-qa", name="Web Q&A", description="Web-grounded answers.")],
)

SYSTEM = "You are a research assistant. Use the web results to answer, and cite source URLs."


def _web_context(result: dict) -> str:
    """Prompt context from a web_search result.

    web_search returns a Bing-grounded `answer` with cited `sources`; the older
    `results` list (name/snippet/url) is still accepted.
    """
    if result.get("answer"):
        sources = "\n".join(
            f"- {s.get('name')} ({s.get('url')})" for s in result.get("sources", [])
        )
        return f"{result['answer']}\n\nSources:\n{sources}" if sources else result["answer"]
    return "\n".join(
        f"- {r.get('name')}: {r.get('snippet')} ({r.get('url')})" for r in result.get("results", [])
    )


async def handle_message_bus_task(task: TaskMessage) -> dict:
    """Process a task from the message bus."""
    prompt = task.payload.get("prompt", "")
    # MCP-only token, unsealed and verified by AgentWorker. The message never
    # carries the user's agents token.
    mcp_token = task.mcp_token

    with tracer.start_as_current_span("specialist_research.process") as span:
        span.set_attribute("task.id", task.task_id)
        span.set_attribute("session.id", task.session_id)
        span.set_attribute("prompt.length", len(prompt))

        try:
            # Already an MCP token (the supervisor did the OBO exchange).
            mcp = McpClient(settings.mcp_server_url, bearer_token=mcp_token)
            result = await mcp.call_tool("web_search", {"query": prompt, "count": 5})
            snippets = _web_context(result)

            # The specialist's own managed identity (Agent app role) for APIM.
            llm = AoaiClient(managed_identity=True)
            content = await llm.chat(
                [
                    {"role": "system", "content": SYSTEM},
                    {"role": "user", "content": f"Web results:\n{snippets}\n\nQuestion: {prompt}"},
                ]
            )

            span.set_attribute("processing.success", True)
            return {"content": content}

        except Exception as exc:
            span.set_attribute("processing.error", str(exc))
            return {"error": str(exc)}


# Keep the A2A HTTP endpoint for backward compatibility
async def handle(request, caller: CallerContext) -> str:
    """A2A HTTP handler (legacy, for direct calls)."""
    prompt = request.message.content
    token = caller.raw_token

    mcp = McpClient(settings.mcp_server_url, bearer_token=token, target_agent="mcp")
    result = await mcp.call_tool("web_search", {"query": prompt, "count": 5})
    snippets = _web_context(result)

    llm = AoaiClient(managed_identity=True)
    return await llm.chat(
        [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": f"Web results:\n{snippets}\n\nQuestion: {prompt}"},
        ]
    )


@asynccontextmanager
async def _lifespan(app: FastAPI) -> None:  # noqa: ARG001
    """Start the background worker that processes messages from the 'research' subscription."""
    worker = AgentWorker("research", handle_message_bus_task)
    task = asyncio.create_task(worker.start())
    try:
        yield
    finally:
        await worker.stop()
        task.cancel()


app = create_agent_app(CARD, handle, lifespan=_lifespan)
