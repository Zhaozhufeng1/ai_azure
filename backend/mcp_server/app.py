"""MCP server exposing tools to the agents: ai_search, web_search, key_vault, and storage_docs.

Deployed as its own ACA app. Authenticates callers via Entra and enforces
document-level ACL on AI Search and blob storage using the caller's Entra group claims.

Outbound tool calls (AI Search, Key Vault, Storage, the web search Foundry
agent) go through the APIM facades (/search, /keyvault, /blob, /foundry;
infra/apim_outbound.tf) with the MCP managed identity's token, forwarded
unchanged: no keys, and narrowly scoped role assignments on each service
(Terraform identity and web_search modules).

Includes OpenTelemetry instrumentation for tracing and monitoring,
content safety moderation, and rate limiting.
"""

from __future__ import annotations

import os

from fastapi import Depends, FastAPI
from stss_kill_switch import enforce_http, this_agent
from stss_shared.auth import CallerContext, validate_user_token
from stss_shared.content_safety import format_categories, moderate_text
from stss_shared.rate_limiter import check_rate_limit
from stss_shared.redaction import redact
from stss_shared.telemetry import add_span_attributes, get_tracer, security_event, setup_telemetry
from pydantic import BaseModel

from .tools import ai_search, key_vault, storage_docs, web_search

# Initialize OpenTelemetry
setup_telemetry(
    service_name="mcp-server",
    app_insights_connection_string=os.environ.get("APP_INSIGHTS_CONNECTION_STRING"),
    agent_type="mcp",
)

app = FastAPI(title="stss-mcp-server", version="0.1.0")
tracer = get_tracer("mcp-server")

TOOLS = [ai_search.SCHEMA, web_search.SCHEMA, key_vault.SCHEMA, storage_docs.SCHEMA]


class ToolCall(BaseModel):
    name: str
    arguments: dict
    caller_groups: list[str] = []  # Ignored: groups come from the token. Kept for compatibility.


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/tools")
async def list_tools() -> dict:
    """MCP tool discovery."""
    return {"tools": TOOLS}


@app.post("/tools/call")
async def call_tool(
    call: ToolCall,
    # A user's (delegated) MCP token: app-only tokens are rejected.
    caller: CallerContext = Depends(validate_user_token),
    _: None = Depends(check_rate_limit),
) -> dict:
    # Only groups from the validated token are trusted. `call.caller_groups` is
    # caller-supplied and ignored; falling back to it would let any caller claim
    # any group and bypass document-level ACLs.
    groups = caller.groups

    # Kill switch: the MCP server, or the tool for every caller (the calling
    # agent is not known here; agent-specific routes are checked by McpClient).
    await enforce_http(
        "mcp.tools_call", agent=this_agent("mcp"), route=f"*:{call.name}", caller_oid=caller.oid
    )

    # Content safety moderation on tool arguments
    moderation = await moderate_text(str(call.arguments))
    if not moderation.approved:
        security_event(
            "content_blocked",
            moderation.reason or "Tool arguments blocked by Content Safety",
            caller_oid=caller.oid,
            direction="tool_input",
            tool=call.name,
            categories=format_categories(moderation.categories),
            severity=moderation.severity.name,
            text_redacted=redact(str(call.arguments), max_chars=300),
        )
        return {"error": moderation.reason}

    # Add trace attributes for monitoring
    add_span_attributes(
        {
            "agent.type": "mcp",
            "tool.name": call.name,
            "caller.oid": caller.oid,
            "caller.groups": ",".join(groups),
        }
    )

    with tracer.start_as_current_span(f"tool_{call.name}") as span:
        span.set_attribute("tool.name", call.name)
        span.set_attribute("caller.groups", ",".join(groups))

        if call.name == "ai_search":
            result = await ai_search.run(call.arguments, caller_groups=groups)
        elif call.name == "web_search":
            result = await web_search.run(call.arguments, caller_oid=caller.oid)
        elif call.name == "key_vault":
            result = await key_vault.run(
                call.arguments, caller_oid=caller.oid, caller_groups=groups
            )
        elif call.name == "storage_docs":
            result = await storage_docs.run(call.arguments, caller_groups=groups)
        else:
            result = {"error": f"unknown tool: {call.name}"}

        if "error" not in result:
            span.set_attribute("result.count", len(result.get("results", [])))

    return result
