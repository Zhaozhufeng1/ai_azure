"""Reusable FastAPI app factory for an A2A agent.

Each agent (supervisor, research, hr) builds on this: it serves /healthz and an
Agent Card for discovery. Agents receive work only from Service Bus (their
AgentWorker, started in the app lifespan); none answers a task over HTTP.

The entry agent (the supervisor, behind APIM) also accepts user requests
asynchronously (accept_tasks=True, see task_intake.py):

  POST /a2a/tasks       validate the token, kill switch, moderate the input,
                        queue the task on Service Bus -> 202 + task ID
  GET  /a2a/tasks/{id}  the task's status and, once done, its answer (owner only)

and serves the caller's conversation history (conversation_store.py), owner
only, across browsers and devices:

  GET    /conversations?window=recent|older   the sidebar (last 30 days) or
                                              "Older conversations" (30-90)
  GET    /conversations/{id}                  one conversation's turns
  DELETE /conversations/{id}                  delete it, and all stored with it
  DELETE /conversations?scope=recent|all      "Clear" (the sidebar's) or
                                              "Forget everything"

Each accepted request is a conversation turn (stss_shared.turn_context): its ID
is returned in the X-Turn-Id response header, and the inbox worker logs the
turn's completion.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from stss_kill_switch import enforce_http, this_agent
from pydantic import BaseModel

from . import conversation_store, feedback_store, memory_store, task_store
from .a2a import A2ATaskRequest, A2ATaskResponse, AgentCard, registry_card
from .auth import CallerContext, require_gateway, validate_token
from .config import get_settings
from .content_safety import format_categories, moderate_text
from .rate_limiter import check_rate_limit
from .redaction import redact
from .task_intake import GENERIC_FAILURE, IntakeError, submit_task
from .telemetry import (
    add_span_attributes,
    client_ip_of,
    security_event,
    setup_telemetry,
)
from .turn_context import CONVERSATION_ID_HEADER, TURN_ID_HEADER, Turn, start_turn

logger = logging.getLogger(__name__)

# Optional lifespan: an async context manager for startup/shutdown logic.
Lifespan = Callable[[FastAPI], AsyncIterator[None]]

# Suggested polling interval for GET /a2a/tasks/{id}, in seconds.
POLL_AFTER_SECONDS = "2"
TIMED_OUT = "The request took too long to complete. Please try again."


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


class MemorySetting(BaseModel):
    enabled: bool


class TurnFeedback(BaseModel):
    # Thumbs up / down on one answer; null clears the rating.
    rating: Literal["up", "down"] | None


def _memories_of(record: task_store.TaskRecord) -> list[str]:
    try:
        value = json.loads(record.memories or "[]")
    except json.JSONDecodeError:
        return []
    return [str(m) for m in value] if isinstance(value, list) else []


def create_agent_app(
    card: AgentCard,
    lifespan: Lifespan | None = None,
    *,
    accept_tasks: bool = False,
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

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "agent": card.name}

    @app.get("/.well-known/agent-card.json")
    async def agent_card() -> dict:
        return registry_card(card, agent_id).model_dump()

    if not accept_tasks:
        return app

    @app.post("/a2a/tasks", response_model=A2ATaskResponse, status_code=202)
    async def submit(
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

        add_span_attributes(
            {
                "agent.type": card.name,
                "caller.oid": caller.oid,
                "caller.groups": ",".join(caller.groups),
            }
        )

        client_ip = client_ip_of(http_request)
        with (
            start_turn(
                http_request.headers.get(CONVERSATION_ID_HEADER),
                http_request.headers.get(TURN_ID_HEADER),
                agent=card.name,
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
                "Task from %s",
                caller.oid,
                extra={
                    "event_category": "conversation",
                    "caller_oid": caller.oid,
                    "prompt_redacted": redact(request.message.content),
                },
            )

            # Content safety moderation on the user's message, before queuing,
            # so a blocked prompt gets an immediate 400.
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

            try:
                record = await submit_task(
                    request.message.content,
                    caller,
                    turn,
                    agent=agent_id,
                    client_ip=client_ip,
                )
            except IntakeError as exc:
                logger.error("Task not accepted: %s", exc)
                turn.outcome = "error"
                raise HTTPException(status_code=503, detail=GENERIC_FAILURE) from exc

            # The inbox worker logs turn_completed when the answer is ready.
            turn.deferred = True
            add_span_attributes({"task.id": record.task_id})
            # Relative to /<api>/a2a/tasks: resolves to /<api>/a2a/tasks/{id}.
            http_response.headers["Location"] = f"tasks/{record.task_id}"
            http_response.headers["Retry-After"] = POLL_AFTER_SECONDS
            return A2ATaskResponse(task_id=record.task_id, status=record.status)

    @app.get("/a2a/tasks/{task_id}", response_model=A2ATaskResponse)
    async def task_status(
        task_id: str,
        http_response: Response,
        _gateway: None = Depends(require_gateway),
        caller: CallerContext = Depends(validate_token),
    ) -> A2ATaskResponse:
        # Polling is not rate-limited like POST (a cheap, owner-only read).
        try:
            record = await task_store.load(task_id)
        except task_store.TaskStoreError as exc:
            logger.error("Task %s status unavailable: %s", task_id, exc)
            raise HTTPException(status_code=503, detail=GENERIC_FAILURE) from exc
        # Someone else's task is reported as missing, not forbidden.
        if record is None or record.caller_oid != caller.oid:
            raise HTTPException(status_code=404, detail="Task not found")

        if record.is_stale(get_settings().task_result_timeout_seconds):
            return A2ATaskResponse(task_id=task_id, status=task_store.FAILED, content=TIMED_OUT)
        if record.status in task_store.PENDING_STATES:
            http_response.headers["Retry-After"] = POLL_AFTER_SECONDS
            return A2ATaskResponse(task_id=task_id, status=record.status)
        if record.status == task_store.FAILED:
            return A2ATaskResponse(task_id=task_id, status=record.status, content=record.error)
        return A2ATaskResponse(
            task_id=task_id,
            status=record.status,
            content=record.content,
            memories=_memories_of(record),
        )

    # --- Conversation history: the caller's own only (oid from the token) ---

    def _history_unavailable(exc: Exception) -> HTTPException:
        logger.error("Conversation history unavailable: %s", exc)
        return HTTPException(status_code=503, detail="History is unavailable. Please try again.")

    @app.get("/conversations")
    async def list_conversations(
        window: str = Query(conversation_store.RECENT, pattern="^(recent|older)$"),
        _gateway: None = Depends(require_gateway),
        caller: CallerContext = Depends(validate_token),
    ) -> dict:
        try:
            convs = await conversation_store.list_conversations(caller.oid, window)
        except conversation_store.ConversationStoreError as exc:
            raise _history_unavailable(exc) from exc
        return {"conversations": [c.to_api() for c in convs]}

    @app.get("/conversations/{conversation_id}")
    async def get_conversation(
        conversation_id: str,
        _gateway: None = Depends(require_gateway),
        caller: CallerContext = Depends(validate_token),
    ) -> dict:
        try:
            found = await conversation_store.get_conversation(caller.oid, conversation_id)
        except conversation_store.ConversationStoreError as exc:
            raise _history_unavailable(exc) from exc
        # Someone else's conversation is reported as missing, not forbidden.
        if found is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        conv, turns = found
        return {**conv.to_api(), "turns": turns}

    @app.put("/conversations/{conversation_id}/turns/{turn_id}/feedback")
    async def put_turn_feedback(
        conversation_id: str,
        turn_id: str,
        feedback: TurnFeedback,
        _gateway: None = Depends(require_gateway),
        caller: CallerContext = Depends(validate_token),
    ) -> dict:
        try:
            record = await feedback_store.rate_turn(
                caller, conversation_id, turn_id, feedback.rating
            )
        except (
            conversation_store.ConversationStoreError,
            feedback_store.FeedbackStoreError,
        ) as exc:
            raise _history_unavailable(exc) from exc
        # Someone else's turn is reported as missing, not forbidden.
        if record is None:
            raise HTTPException(status_code=404, detail="Turn not found")
        # The analysis record (AppTraces; joins the turn's audit envelope on
        # turn_id). IDs and the rating only, never the prompt or the answer.
        logger.info(
            "Turn rated %s",
            feedback.rating or "none",
            extra={
                "event_category": "feedback",
                "event_type": "turn_feedback",
                "turn_id": turn_id,
                "conversation_id": conversation_id,
                "rating": feedback.rating or "none",
                "caller_oid": caller.oid,
            },
        )
        return {"turnId": turn_id, "rating": feedback.rating}

    @app.delete("/conversations/{conversation_id}", status_code=204)
    async def delete_conversation(
        conversation_id: str,
        _gateway: None = Depends(require_gateway),
        caller: CallerContext = Depends(validate_token),
    ) -> Response:
        try:
            if await conversation_store.get_conversation(caller.oid, conversation_id) is None:
                raise HTTPException(status_code=404, detail="Conversation not found")
            # Memory first (M4): if it cannot be deleted, nothing is.
            await memory_store.delete_conversation(caller.oid, conversation_id)
            deleted = await conversation_store.delete_conversation(caller.oid, conversation_id)
        except (conversation_store.ConversationStoreError, memory_store.MemoryStoreError) as exc:
            raise _history_unavailable(exc) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail="Conversation not found")
        logger.info(
            "Conversation deleted",
            extra={"event_category": "conversation", "caller_oid": caller.oid},
        )
        return Response(status_code=204)

    @app.delete("/conversations")
    async def delete_conversations(
        scope: str = Query(..., pattern="^(recent|all)$"),
        _gateway: None = Depends(require_gateway),
        caller: CallerContext = Depends(validate_token),
    ) -> dict:
        try:
            # Memory first (M4). "all" (Forget everything) removes every memory
            # item; "recent" those of the conversations it deletes.
            if scope == conversation_store.ALL:
                await memory_store.delete_user(caller.oid)
            else:
                for conv in await conversation_store.list_conversations(
                    caller.oid, conversation_store.RECENT
                ):
                    await memory_store.delete_conversation(caller.oid, conv.conversation_id)
            count = await conversation_store.delete_conversations(caller.oid, scope)
        except (conversation_store.ConversationStoreError, memory_store.MemoryStoreError) as exc:
            raise _history_unavailable(exc) from exc
        logger.info(
            "Conversations deleted (%s)",
            scope,
            extra={"event_category": "conversation", "caller_oid": caller.oid, "count": count},
        )
        return {"deleted": count}

    # --- Long-term memory: opt-in per user (off by default) ---

    @app.get("/memory/settings")
    async def get_memory_setting(
        _gateway: None = Depends(require_gateway),
        caller: CallerContext = Depends(validate_token),
    ) -> dict:
        try:
            return {"enabled": await conversation_store.memory_enabled(caller.oid)}
        except conversation_store.ConversationStoreError as exc:
            raise _history_unavailable(exc) from exc

    @app.put("/memory/settings")
    async def put_memory_setting(
        setting: MemorySetting,
        _gateway: None = Depends(require_gateway),
        caller: CallerContext = Depends(validate_token),
    ) -> dict:
        deleted = 0
        try:
            if not setting.enabled:
                # Turning memory off forgets it: nothing is kept for later.
                deleted = await memory_store.delete_user(caller.oid)
            await conversation_store.set_memory_enabled(caller.oid, setting.enabled)
        except (conversation_store.ConversationStoreError, memory_store.MemoryStoreError) as exc:
            raise _history_unavailable(exc) from exc
        logger.info(
            "Memory %s",
            "enabled" if setting.enabled else "disabled",
            extra={"event_category": "conversation", "caller_oid": caller.oid},
        )
        return {"enabled": setting.enabled, "deleted": deleted}

    return app
