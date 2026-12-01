"""Research specialist agent: answers using the MCP `web_search` tool.

Processes tasks from the message bus (Service Bus subscription).
Service Bus is the only way in: there is no HTTP task endpoint. Bus tasks
carry an MCP token the supervisor obtained by OBO.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from stss_shared import eval_tracing
from stss_shared.a2a import AgentCard, AgentSkill
from stss_shared.agent_app import create_agent_app
from stss_shared.aoai_client import AoaiClient
from stss_shared.clock import today_line
from stss_shared.config import get_settings
from stss_shared.mcp_client import McpClient
from stss_shared.message_bus import AgentWorker, TaskMessage
from stss_shared.telemetry import get_tracer

settings = get_settings()
tracer = get_tracer("specialist-research")

CARD = AgentCard(
    name="specialist-research",
    description="Answers public-information questions using web search.",
    url="/",
    skills=[AgentSkill(id="web-qa", name="Web Q&A", description="Web-grounded answers.")],
)

SYSTEM = (
    "You are a research assistant for complex questions. Work through the question "
    "step by step using the web results: compare sources, note where they disagree "
    "or may be out of date, and cite source URLs. If the results do not answer the "
    "question, say what is missing."
)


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
        eval_tracing.mark(span, eval_tracing.CHAIN, name="research.answer")
        eval_tracing.set_input(span, prompt)

        try:
            # Already an MCP token (the supervisor did the OBO exchange).
            mcp = McpClient(settings.mcp_server_url, bearer_token=mcp_token)
            result = await mcp.call_tool("web_search", {"query": prompt, "count": 5})
            if result.get("blocked"):
                # The outbound check stopped the query (plan L4): say so, no search.
                span.set_attribute("processing.blocked", True)
                return {"content": str(result.get("error", "")), "document_groups": []}
            snippets = _web_context(result)

            # The specialist's own managed identity (Agent app role) for APIM.
            llm = AoaiClient(managed_identity=True)
            content = await llm.chat(
                [
                    {"role": "system", "content": f"{SYSTEM}\n{today_line()}"},
                    {"role": "user", "content": f"Web results:\n{snippets}\n\nQuestion: {prompt}"},
                ]
            )

            span.set_attribute("processing.success", True)
            eval_tracing.set_output(span, content)
            # Web results only: no internal documents (labelled "general").
            return {"content": content, "document_groups": []}

        except Exception as exc:
            span.set_attribute("processing.error", str(exc))
            return {"error": str(exc)}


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


app = create_agent_app(CARD, lifespan=_lifespan)
