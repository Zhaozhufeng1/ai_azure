"""HR specialist agent: answers using the AI Search HR knowledge base.

Calls the MCP server's `ai_search` tool, propagating the caller's Entra group
claims so that document-level ACL trimming is enforced.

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
    name="specialist-hr",
    description="Answers HR questions grounded in the access-controlled HR corpus.",
    url="/",
    skills=[AgentSkill(id="hr-qa", name="HR Q&A", description="Grounded HR answers.")],
)

SYSTEM = (
    "You are an HR assistant. Answer ONLY from the provided context passages. "
    "If the answer is not present, say you don't have access to that information."
)


async def handle(request: A2ATaskRequest, caller: CallerContext) -> str:
    prompt = request.message.content
    token = caller.raw_token

    # Use OBO token exchange for MCP calls
    mcp = McpClient(settings.mcp_server_url, bearer_token=token, target_agent="mcp")
    result = await mcp.call_tool(
        "ai_search",
        {"query": prompt, "top": 5},
        caller_groups=request.caller_groups or caller.groups,
    )
    passages = "\n\n".join(doc.get("content", "") for doc in result.get("results", []))

    llm = AoaiClient(bearer_token=token)
    return await llm.chat(
        [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": f"Context:\n{passages}\n\nQuestion: {prompt}"},
        ]
    )


app = create_agent_app(CARD, handle)
