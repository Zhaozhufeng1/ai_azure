"""HR specialist agent: answers using the AI Search HR knowledge base.

Processes tasks from the message bus (Service Bus subscription).
Calls the MCP server's `ai_search` tool, propagating the caller's Entra group
claims so that document-level ACL trimming is enforced.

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
tracer = get_tracer("specialist-hr")

CARD = AgentCard(
    name="specialist-hr",
    description="Answers HR questions grounded in the access-controlled HR corpus.",
    url="/",
    skills=[AgentSkill(id="hr-qa", name="HR Q&A", description="Grounded HR answers.")],
)

SYSTEM = (
    "You are an HR assistant. Answer ONLY from the provided context passages. "
    "If the answer is not present, say you don't have access to that information."
)


async def handle_message_bus_task(task: TaskMessage) -> dict:
    """Process a task from the message bus.

    This is called by the AgentWorker when a message arrives on the
    'hr' subscription.
    """
    prompt = task.payload.get("prompt", "")
    # MCP-only token, unsealed and verified by AgentWorker. The message never
    # carries the user's agents token.
    mcp_token = task.mcp_token
    # Set by AgentWorker from the verified token, not from the message body.
    caller_groups = task.caller_groups

    with tracer.start_as_current_span("specialist_hr.process") as span:
        span.set_attribute("task.id", task.task_id)
        span.set_attribute("session.id", task.session_id)
        span.set_attribute("prompt.length", len(prompt))

        try:
            # Already an MCP token (the supervisor did the OBO exchange).
            mcp = McpClient(settings.mcp_server_url, bearer_token=mcp_token)
            result = await mcp.call_tool(
                "ai_search",
                {"query": prompt, "top": 5},
                caller_groups=caller_groups,
            )
            passages = "\n\n".join(doc.get("content", "") for doc in result.get("results", []))

            # The specialist's own managed identity (Agent app role) for APIM.
            llm = AoaiClient(managed_identity=True)
            content = await llm.chat(
                [
                    {"role": "system", "content": SYSTEM},
                    {"role": "user", "content": f"Context:\n{passages}\n\nQuestion: {prompt}"},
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

    try:
        mcp = McpClient(settings.mcp_server_url, bearer_token=token, target_agent="mcp")
        result = await mcp.call_tool(
            "ai_search",
            {"query": prompt, "top": 5},
            caller_groups=request.caller_groups or caller.groups,
        )
        passages = "\n\n".join(doc.get("content", "") for doc in result.get("results", []))

        llm = AoaiClient(managed_identity=True)
        return await llm.chat(
            [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": f"Context:\n{passages}\n\nQuestion: {prompt}"},
            ]
        )
    except Exception as exc:
        return f"I encountered an error while searching: {exc}"


@asynccontextmanager
async def _lifespan(app: FastAPI) -> None:  # noqa: ARG001
    """Start the background worker that processes messages from the 'hr' subscription."""
    worker = AgentWorker("hr", handle_message_bus_task)
    task = asyncio.create_task(worker.start())
    try:
        yield
    finally:
        await worker.stop()
        task.cancel()


app = create_agent_app(CARD, handle, lifespan=_lifespan)
