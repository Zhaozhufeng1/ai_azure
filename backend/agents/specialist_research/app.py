"""Research specialist agent: answers using the MCP `web_search` tool.

Uses OBO token exchange to authenticate to the MCP server.
"""

from __future__ import annotations

from igm_shared.a2a import A2ATaskRequest, AgentCard, AgentSkill
from igm_shared.agent_app import create_agent_app
from igm_shared.aoai_client import AoaiClient
from igm_shared.auth import CallerContext
from igm_shared.config import get_settings
from igm_shared.mcp_client import McpClient

settings = get_settings()

CARD = AgentCard(
    name="specialist-research",
    description="Answers public-information questions using web search.",
    url="/",
    skills=[AgentSkill(id="web-qa", name="Web Q&A", description="Web-grounded answers.")],
)

SYSTEM = "You are a research assistant. Use the web results to answer, and cite source URLs."


async def handle(request: A2ATaskRequest, caller: CallerContext) -> str:
    prompt = request.message.content
    token = caller.raw_token

    # Use OBO token exchange for MCP calls
    mcp = McpClient(settings.mcp_server_url, bearer_token=token, target_agent="mcp")
    result = await mcp.call_tool("web_search", {"query": prompt, "count": 5})
    snippets = "\n".join(
        f"- {r.get('name')}: {r.get('snippet')} ({r.get('url')})" for r in result.get("results", [])
    )

    llm = AoaiClient(bearer_token=token)
    return await llm.chat(
        [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": f"Web results:\n{snippets}\n\nQuestion: {prompt}"},
        ]
    )


app = create_agent_app(CARD, handle)
