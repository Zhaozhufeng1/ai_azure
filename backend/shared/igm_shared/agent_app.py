"""Reusable FastAPI app factory for an A2A agent.

Each agent (supervisor, research, hr) builds on this: it serves an Agent Card
for discovery and an /a2a/tasks endpoint to receive delegated tasks.

Includes OpenTelemetry instrumentation for tracing and monitoring,
content safety moderation, and rate limiting. Each request to the entry agent
is a conversation turn (igm_shared.turn_context): its ID is returned in the
X-Turn-Id response header.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from igm_kill_switch import KillSwitchEngaged, enforce_http, http_error, this_agent

from .a2a import A2ATaskRequest, A2ATaskResponse, AgentCard
from .auth import CallerContext, require_gateway, validate_token
from .config import get_settings
from .content_safety import format_categories, moderate_text
from .rate_limiter import check_rate_limit
from .redaction import redact
from .telemetry import (
    add_span_attributes,
    client_ip_of,
    get_tracer,
    security_event,
    setup_telemetry,
)
from .turn_context import CONVERSATION_ID_HEADER, TURN_ID_HEADER, Turn, start_turn

logger = logging.getLogger(__name__)


# A handler takes the incoming task and returns response text.
TaskHandler = Callable[[A2ATaskRequest, CallerContext], Awaitable[str]]

# Optional lifespan: an async context manager for startup/shutdown logic.
Lifespan = Callable[[FastAPI], AsyncIterator[None]]


@contextmanager
def _turn_id_on_errors(turn: Turn) -> Iterator[None]:
    """Put X-Turn-Id on an HTTPException leaving the turn (400, 503, ...).

    FastAPI drops the injected Response when an HTTPException is raised, so the
    header set on it only reaches successful answers.
    """
    try:
        yield
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), TURN_ID_HEADER: turn.turn_id}
        raise


def create_agent_app(
    card: AgentCard,
    handler: TaskHandler,
    lifespan: Lifespan | None = None,
) -> FastAPI:
    get_settings()
    # Kill switch identity: AGENT_ROLE (set by Terraform), else the card name.
    agent_id = this_agent(card.name)

    # Initialize OpenTelemetry
    setup_telemetry(
        service_name=card.name,
        app_insights_connection_string=os.environ.get("APP_INSIGHTS_CONNECTION_STRING"),
        agent_type=card.name,
    )

    app = FastAPI(title=card.name, version=card.version, lifespan=lifespan)
    tracer = get_tracer(card.name)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "agent": card.name}

    @app.get("/.well-known/agent-card.json")
    async def agent_card() -> dict:
        return card.model_dump()

    @app.post("/a2a/tasks", response_model=A2ATaskResponse)
    async def handle_task(
        request: A2ATaskRequest,
        http_request: Request,
        http_response: Response,
        _gateway: None = Depends(require_gateway),
        caller: CallerContext = Depends(validate_token),
        _: None = Depends(check_rate_limit),
    ) -> A2ATaskResponse:
        # Caller identity comes only from the validated token; values in the
        # request body are caller-supplied and would allow claiming any group.
        request.caller_oid = caller.oid
        request.caller_groups = caller.groups

        # Add trace attributes for monitoring
        add_span_attributes(
            {
                "agent.type": card.name,
                "task.id": request.task_id or "",
                "caller.oid": caller.oid,
                "caller.groups": ",".join(caller.groups),
            }
        )

        task_id = request.task_id or ""
        client_ip = client_ip_of(http_request)
        # The entry agent starts the turn; an internal call joins the bound one.
        with (
            start_turn(
                http_request.headers.get(CONVERSATION_ID_HEADER),
                http_request.headers.get(TURN_ID_HEADER),
                agent=card.name,
                task_id=task_id,
                caller_oid=caller.oid,
                client_ip=client_ip,
            ) as turn,
            _turn_id_on_errors(turn),
        ):
            http_response.headers[TURN_ID_HEADER] = turn.turn_id
            # Kill switch (global or this agent): 503 before any work is done.
            try:
                await enforce_http(
                    "a2a_tasks", agent=agent_id, caller_oid=caller.oid, client_ip=client_ip
                )
            except HTTPException:
                turn.outcome = "killed"
                raise
            # Prompt text only after redaction (secrets, emails, phone numbers, ...).
            logger.info(
                "Task %s from %s",
                task_id,
                caller.oid,
                extra={
                    "event_category": "conversation",
                    "task_id": task_id,
                    "caller_oid": caller.oid,
                    "prompt_redacted": redact(request.message.content),
                },
            )

            # Content safety moderation on the user's message
            moderation = await moderate_text(request.message.content)
            if not moderation.approved:
                security_event(
                    "content_blocked",
                    moderation.reason or "Input blocked by Content Safety",
                    caller_oid=caller.oid,
                    client_ip=client_ip,
                    direction="input",
                    categories=format_categories(moderation.categories),
                    severity=moderation.severity.name,
                    text_redacted=redact(request.message.content, max_chars=300),
                )
                turn.outcome = "blocked_input"
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "content_safety",
                        "message": moderation.reason,
                        "categories": moderation.categories,
                    },
                )

            with tracer.start_as_current_span("handle_task") as span:
                span.set_attribute("task.id", request.task_id or "")
                span.set_attribute("agent.type", card.name)
                span.set_attribute("moderation.severity", moderation.severity.value)
                try:
                    content = await handler(request, caller)
                except KillSwitchEngaged as exc:
                    # A kill engaged mid-request (this agent, a model or a route).
                    turn.outcome = "killed"
                    raise http_error(exc) from exc

            # Content safety moderation on the agent's response
            response_moderation = await moderate_text(content)
            if not response_moderation.approved:
                security_event(
                    "content_blocked",
                    response_moderation.reason or "Answer censored by Content Safety",
                    caller_oid=caller.oid,
                    client_ip=client_ip,
                    direction="output",
                    categories=format_categories(response_moderation.categories),
                    severity=response_moderation.severity.name,
                )
                turn.outcome = "censored_output"
                content = (
                    "I'm unable to provide a response to that query at this time. "
                    "Please rephrase your question or contact your administrator."
                )

            logger.info(
                "Task %s answered",
                task_id,
                extra={
                    "event_category": "conversation",
                    "task_id": task_id,
                    "caller_oid": caller.oid,
                    "answer_redacted": redact(content),
                },
            )
            return A2ATaskResponse(
                task_id=request.task_id or str(uuid.uuid4()),
                status="completed",
                content=content,
            )

    return app
