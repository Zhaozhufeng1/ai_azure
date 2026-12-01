"""Asynchronous intake for the entry agent: Service Bus in front of every agent.

User requests reach the supervisor through APIM, but the supervisor does not
answer them on that HTTP request:

  POST /a2a/tasks   (agent_app)  validate token, kill switch, moderate the input,
                                 then submit_task():
                                   - OBO: user token -> MCP-only token
                                   - seal it with this agent's own Key Vault key
                                   - task store: `submitted`
                                   - publish to agent-tasks (target = this agent)
                                 -> 202 + task ID
  InboxWorker                    reads the agent's inbox subscription, opens and
                                 verifies the token, runs the agent's handler
                                 (route, fan out over Service Bus, aggregate),
                                 moderates the answer, stores `completed` or
                                 `failed`, and logs the turn's turn_completed.
  GET /a2a/tasks/{id} (agent_app) reads the task store (owner only).

The user's token itself is never published: only the MCP token, sealed so that
only this agent's identity can unwrap it (see task_token.py).
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

from stss_kill_switch import KillSwitchEngaged

from . import context, conversation_store, labels, task_store
from .auth import CallerContext, verify_token
from .config import get_settings
from .content_safety import format_categories, moderate_text
from .message_bus import (
    GATEWAY_SOURCE,
    AgentWorker,
    MessageBusPublisher,
    TaskHandler,
    TaskMessage,
)
from .obo import OboError, exchange_token
from .redaction import redact
from .task_token import TaskTokenError, open_sealed, seal
from .telemetry import security_event
from .turn_context import Turn, current_turn, record_turn_completed

logger = logging.getLogger(__name__)

# What the user sees; details go to logs only.
GENERIC_FAILURE = "I encountered an issue while processing your request. Please try again later."
KILLED_MESSAGE = "This assistant is temporarily unavailable. Please try again later."
CENSORED_ANSWER = (
    "I'm unable to provide a response to that query at this time. "
    "Please rephrase your question or contact your administrator."
)


class IntakeError(Exception):
    """The request could not be accepted (nothing was queued)."""


async def submit_task(
    prompt: str,
    caller: CallerContext,
    turn: Turn,
    *,
    agent: str,
    client_ip: str = "",
) -> task_store.TaskRecord:
    """Queue a user request for `agent`'s inbox worker and record it as submitted."""
    s = get_settings()
    if not (s.servicebus_fully_qualified_namespace or s.servicebus_connection_string):
        raise IntakeError("Service Bus is not configured")

    try:
        # None only in local dev without a tenant: the user token is used as is.
        mcp_token = await exchange_token(caller.raw_token, s.mcp_api_scope) or caller.raw_token
        sealed = await seal(mcp_token, agent)
    except (OboError, TaskTokenError) as exc:
        raise IntakeError(f"Could not prepare the task token: {exc}") from exc

    accepted_at = time.time()
    record = task_store.TaskRecord(
        task_id=str(uuid.uuid4()),
        caller_oid=caller.oid,
        conversation_id=turn.conversation_id,
        turn_id=turn.turn_id,
        accepted_at=accepted_at,
    )
    try:
        await task_store.save(record)
    except task_store.TaskStoreError as exc:
        raise IntakeError(str(exc)) from exc

    message = TaskMessage(
        task_id=record.task_id,
        session_id=record.task_id,
        source=GATEWAY_SOURCE,
        target=agent,
        message_type="request",
        payload={
            "prompt": prompt,
            "mcp_token": sealed,
            "accepted_at": accepted_at,
            "conversation_id": turn.conversation_id,
            "turn_id": turn.turn_id,
            "client_ip": client_ip,
        },
        caller_oid=caller.oid,
        caller_groups=caller.groups,
    )
    try:
        async with MessageBusPublisher() as publisher:
            await publisher.publish(message)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Could not queue task %s", record.task_id)
        record.status = task_store.FAILED
        record.error = GENERIC_FAILURE
        try:
            await task_store.save(record)
        except task_store.TaskStoreError:
            logger.warning("Could not mark task %s failed", record.task_id)
        raise IntakeError(f"Could not queue the task: {exc}") from exc

    logger.info("Task %s queued for %s", record.task_id, agent)
    return record


class InboxWorker(AgentWorker):
    """Processes the user requests queued for an entry agent by submit_task().

    Differs from a specialist's worker in three ways: the task token is sealed
    with this agent's own key, there is no delegation check (the user called
    this agent; delegation is checked per specialist in fan_out), and the
    result goes to the task store instead of a reply message.
    """

    def __init__(
        self, handler: TaskHandler, *, agent: str, subscription: str | None = None
    ) -> None:
        self._agent_handler = handler
        super().__init__(
            subscription or get_settings().supervisor_inbox_subscription,
            self._run,
            agent=agent,
        )

    async def _authorize(self, task: TaskMessage) -> None:
        s = get_settings()
        token = await open_sealed(task.payload.get("mcp_token"), self._agent)
        audiences = {a for a in (s.mcp_api_audience, s.mcp_api_client_id) if a}
        caller = await verify_token(token, audiences=audiences, require_delegated=True)
        task.caller_oid = caller.oid
        task.caller_groups = caller.groups
        task.mcp_token = token

    async def _run(self, task: TaskMessage) -> dict[str, Any]:
        """Run the agent's handler and moderate its answer. Never raises."""
        try:
            await task_store.update(task.task_id, status=task_store.WORKING)
        except task_store.TaskStoreError:
            logger.warning("Could not mark task %s working", task.task_id)

        try:
            result = await self._agent_handler(task)
        except KillSwitchEngaged as exc:
            return {"error": str(exc), "outcome": "killed"}
        except Exception as exc:  # noqa: BLE001
            logger.exception("%s: task %s failed", self._agent, task.task_id)
            return {"error": str(exc), "outcome": "error"}
        if result.get("error"):
            return {"outcome": "error", **result}

        content = str(result.get("content", ""))
        moderation = await moderate_text(content)
        if not moderation.approved:
            security_event(
                "content_blocked",
                moderation.reason or "Answer censored by Content Safety",
                caller_oid=task.caller_oid,
                client_ip=str(task.payload.get("client_ip", "")),
                direction="output",
                categories=format_categories(moderation.categories),
                severity=moderation.severity.name,
            )
            return {"content": CENSORED_ANSWER, "outcome": "censored_output"}
        replies = await _moderated_replies(task, result.get("agent_replies") or [])
        return {
            "content": content,
            "outcome": "completed",
            "agent_replies": replies,
            "context_labels": result.get("context_labels"),
            "memories": [str(m) for m in result.get("memories") or []][:10],
        }

    async def _reply(self, task: TaskMessage, session_id: str, payload: dict[str, Any]) -> None:
        """Store the result and close the turn (instead of a reply message)."""
        del session_id  # results go to the task store, not the bus
        failed = bool(payload.get("error"))
        outcome = str(payload.get("outcome") or ("error" if failed else "completed"))
        if failed:
            user_error = KILLED_MESSAGE if outcome == "killed" else GENERIC_FAILURE
            changes = {"status": task_store.FAILED, "error": user_error}
        else:
            changes = {
                "status": task_store.COMPLETED,
                "content": str(payload.get("content", "")),
                "memories": json.dumps(payload.get("memories") or []),
            }

        accepted_at = float(task.payload.get("accepted_at") or time.time())
        bound_conversation, bound_turn = current_turn()
        # History first: once the browser sees "completed", the turn is already
        # in the conversation list it refreshes.
        if outcome in ("completed", "censored_output"):
            await _record_history(
                task,
                payload,
                conversation_id=str(task.payload.get("conversation_id") or bound_conversation),
                turn_id=str(task.payload.get("turn_id") or bound_turn),
                accepted_at=accepted_at,
            )

        record = await task_store.update(task.task_id, **changes)
        if record is None:
            # Accepted but never recorded (should not happen): keep the result anyway.
            record = task_store.TaskRecord(
                task_id=task.task_id, caller_oid=task.caller_oid, **changes
            )
            await task_store.save(record)

        # Refresh the per-agent summaries of this conversation (context for
        # the user's other conversations). After "completed": not on the
        # answer's path. Never raises.
        if outcome == "completed" and payload.get("agent_replies"):
            await context.update_summaries(
                task.caller_oid,
                str(task.payload.get("conversation_id") or bound_conversation),
                [str(r.get("agent")) for r in payload["agent_replies"] if r.get("agent")],
            )

        record_turn_completed(
            str(task.payload.get("conversation_id") or bound_conversation),
            str(task.payload.get("turn_id") or bound_turn),
            outcome,
            (time.time() - accepted_at) * 1000,
            agent=self._agent,
            task_id=task.task_id,
            caller_oid=task.caller_oid,
            client_ip=str(task.payload.get("client_ip", "")),
        )
        logger.info(
            "Task %s answered",
            task.task_id,
            extra={
                "event_category": "conversation",
                "task_id": task.task_id,
                "caller_oid": task.caller_oid,
                "answer_redacted": redact(str(payload.get("content") or payload.get("error", ""))),
            },
        )


async def _moderated_replies(task: TaskMessage, replies: list[Any]) -> list[dict[str, Any]]:
    """The specialists' own replies that pass Content Safety (others are dropped).

    Each reply is stored for later reuse as context, so it is moderated on its
    own, not only as part of the combined answer.
    """
    kept: list[dict[str, Any]] = []
    for reply in replies:
        if not isinstance(reply, dict) or not reply.get("agent"):
            continue
        moderation = await moderate_text(str(reply.get("content", "")))
        if moderation.approved:
            kept.append(reply)
        else:
            logger.warning(
                "Reply of %s to task %s not kept in history (Content Safety)",
                reply.get("agent"),
                task.task_id,
            )
    return kept


async def _record_history(
    task: TaskMessage,
    payload: dict[str, Any],
    *,
    conversation_id: str,
    turn_id: str,
    accepted_at: float,
) -> None:
    """Add the turn to the caller's conversation history. Never raises."""
    if not conversation_store.valid_id(conversation_id) or not task.caller_oid:
        logger.info("Task %s not added to history (no conversation)", task.task_id)
        return
    context_labels = _labels_from(payload.get("context_labels"), labels.USER)
    replies = [
        conversation_store.AgentReply(
            agent=str(r["agent"]),
            question=str(r.get("question", "")),
            content=str(r.get("content", "")),
            # The reply's own labels, and those of the context its question
            # was rewritten from (taint).
            labels=labels.combine(
                str(r["agent"]),
                [
                    labels.label_reply(str(r["agent"]), r.get("document_groups")),
                    _labels_from(r.get("question_labels"), str(r["agent"])),
                ],
            ),
        )
        for r in payload.get("agent_replies") or []
    ]
    # The combined answer is built from every reply and the aggregation's
    # context: it carries their union. So does the prompt (the turn's labels).
    answer_labels = labels.combine("supervisor", [r.labels for r in replies] + [context_labels])
    prompt_labels = labels.combine(labels.USER, [answer_labels])
    try:
        await conversation_store.record_turn(
            oid=task.caller_oid,
            conversation_id=conversation_id,
            turn_id=turn_id,
            accepted_at=accepted_at,
            prompt=str(task.payload.get("prompt", "")),
            answer=str(payload.get("content", "")),
            answer_labels=answer_labels,
            replies=replies,
            prompt_labels=prompt_labels,
            memories=[str(m) for m in payload.get("memories") or []],
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Task %s not added to history: %s", task.task_id, exc)


def _labels_from(value: Any, source_agent: str) -> labels.Labels:
    """Labels sent by the handler (a dict); general when absent, restricted when garbled."""
    if value is None:
        return labels.Labels(source_agent)
    if not isinstance(value, dict) or not isinstance(value.get("document_groups", []), list):
        return labels.Labels(source_agent, sensitivity=labels.RESTRICTED)
    return labels.Labels(
        source_agent=source_agent,
        document_groups=tuple(str(g) for g in value.get("document_groups") or []),
        sensitivity=labels.highest([str(value.get("sensitivity") or labels.RESTRICTED)]),
    )
