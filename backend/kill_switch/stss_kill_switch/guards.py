"""Enforcement helpers called at each choke point in the services.

Choke points (Mode 1, the agent / model / tool decisions of each step):

  point           where                              checks
  a2a_tasks       agent_app POST /a2a/tasks          agent (this)
  fan_out         WorkflowOrchestrator, per target   agent (target), route supervisor:<target>
  agent_worker    AgentWorker, per bus task          agent (this), route <source>:<this>
  aoai_client     AoaiClient.chat / embed            agent (this), model (deployment)
  mcp_client      McpClient.call_tool                agent (this), route <this>:<tool>
  mcp.tools_call  MCP POST /tools/call               agent mcp, route *:<tool>
  mcp.web_search  MCP web_search tool                model (web search agent model)

A global kill matches at every point.

Every blocked call emits the security event `kill_switch_blocked`.
"""

from __future__ import annotations

from fastapi import HTTPException

from .enforcer import KillSwitchEngaged, get_kill_switch

USER_MESSAGE = "This assistant is temporarily disabled. Please try again later."


def this_agent(default: str = "") -> str:
    """This process's agent_id (AGENT_ROLE), else `default`."""
    return get_kill_switch().settings.agent_id or default


async def enforce(
    point: str,
    *,
    agent: str | None = None,
    route: str | None = None,
    model: str | None = None,
    caller_oid: str = "",
    client_ip: str = "",
) -> None:
    """Raise KillSwitchEngaged (and log `kill_switch_blocked`) if the call is killed."""
    try:
        await get_kill_switch().check(agent=agent, route=route, model=model, point=point)
    except KillSwitchEngaged as exc:
        _blocked_event(exc, caller_oid=caller_oid, client_ip=client_ip)
        raise


async def enforce_http(
    point: str,
    *,
    agent: str | None = None,
    route: str | None = None,
    model: str | None = None,
    caller_oid: str = "",
    client_ip: str = "",
) -> None:
    """Like enforce(), for FastAPI endpoints: a kill becomes HTTP 503."""
    try:
        await enforce(
            point, agent=agent, route=route, model=model, caller_oid=caller_oid, client_ip=client_ip
        )
    except KillSwitchEngaged as exc:
        raise http_error(exc) from exc


def http_error(exc: KillSwitchEngaged) -> HTTPException:
    """HTTP 503 for a kill. Scope details stay in the logs; only the incident is shown."""
    return HTTPException(
        status_code=503,
        detail={
            "error": "kill_switch",
            "message": USER_MESSAGE,
            "incident_id": exc.kill.incident_id,
        },
        headers={"Retry-After": "300", "X-STSS-Kill-Switch": "engaged"},
    )


def _blocked_event(exc: KillSwitchEngaged, *, caller_oid: str, client_ip: str) -> None:
    from stss_shared.telemetry import security_event

    kill = exc.kill
    security_event(
        "kill_switch_blocked",
        str(exc),
        caller_oid=caller_oid,
        client_ip=client_ip,
        enforcement_point=exc.point,
        enforcing_agent=this_agent(),
        scope=kill.scope,
        target=kill.target,
        incident_id=kill.incident_id,
        kill_reason=kill.reason,
    )
