"""Supervisor agent: routes a user request to the right specialist(s) via async message bus.

- Accepts the user prompt (from the chatbot, via APIM) asynchronously: POST
  /a2a/tasks queues it on Service Bus and returns 202; GET /a2a/tasks/{id}
  returns the answer (igm_shared.agent_app, task_intake).
- Its inbox worker takes the queued request off the supervisor-inbox subscription.
- Builds short-term context per destination from the caller's own labelled
  history (igm_shared.context): each specialist, and the aggregation, gets
  its own standalone rewrite of the message, from the pieces it may receive.
- Uses the LLM to decide which specialist(s) to delegate to.
- Fans out tasks to specialists via Azure Service Bus (async, decoupled).
- Collects replies asynchronously using session-based correlation.
- Aggregates final answer with the LLM.
- Includes content safety moderation, rate limiting, and telemetry.

This async message bus pattern supports hundreds of concurrent users without
blocking HTTP connections to specialists. Each user request gets a unique
session ID for correlation.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from igm_shared import context, conversation_store
from igm_shared.a2a import AgentCard, AgentSkill
from igm_shared.agent_app import create_agent_app
from igm_shared.aoai_client import AoaiClient
from igm_shared.config import get_settings
from igm_shared.labels import AGGREGATION, USER, Labels, destination, may_send
from igm_shared.message_bus import TaskMessage, WorkflowOrchestrator
from igm_shared.task_intake import InboxWorker
from igm_shared.telemetry import add_span_attributes, get_tracer, security_event
from igm_shared.turn_context import current_turn

settings = get_settings()
logger = logging.getLogger(__name__)
tracer = get_tracer("supervisor")

CARD = AgentCard(
    name="supervisor",
    description="Orchestrates specialists to answer HR and research questions.",
    url="/",
    skills=[
        AgentSkill(id="route", name="Route", description="Route requests to specialists."),
        AgentSkill(id="aggregate", name="Aggregate", description="Combine specialist answers."),
    ],
)

ROUTER_SYSTEM = (
    "You are a supervisor that routes a user request to specialists. "
    "Reply with a comma-separated subset of: hr, research. "
    "Use 'hr' for internal/HR policy or employee document questions. "
    "Use 'research' for public/web information. You may choose both. "
    "If the question is not related to either, reply with 'none'."
)


GENERIC_FAILURE = "I encountered an issue while processing your request. Please try again later."

_ASSISTANT_NAMES = {"hr": "HR assistant", "research": "research assistant"}


def _assistant_name(target: str) -> str:
    return _ASSISTANT_NAMES.get(target, f"{target} assistant")


def _no_access_message(denied: list[str]) -> str:
    """Reply when the delegation policy refused every specialist the question needs."""
    names = " or the ".join(_assistant_name(t) for t in denied)
    return (
        "I encountered an issue while processing your request because you lack "
        f"permission or access to the {names}. "
        "Contact your administrator if you need access."
    )


async def _route(prompt: str) -> list[str]:
    # /openai admits only the Agent app role: the supervisor's own identity.
    llm = AoaiClient(managed_identity=True)
    try:
        # No temperature/max_tokens: GPT-5-family (reasoning) models reject
        # max_tokens and any non-default temperature with a 400, and
        # max_completion_tokens also caps hidden reasoning tokens, so a small
        # cap can return an empty answer.
        decision = await llm.chat(
            [
                {"role": "system", "content": ROUTER_SYSTEM},
                {"role": "user", "content": prompt},
            ],
        )
        chosen = [p.strip().lower() for p in decision.split(",")]
        result = [c for c in chosen if c in {"hr", "research"}]
        return result or ["hr"]  # Default to HR if no clear match
    except Exception as exc:
        # If routing fails, default to HR specialist; log it, since every
        # request would otherwise silently go to HR.
        add_span_attributes({"routing.error": str(exc)})
        logger.warning("Routing failed, defaulting to hr: %s", exc)
        return ["hr"]


async def handle_inbox_task(task: TaskMessage) -> dict:
    """Answer a queued user request. Called by the inbox worker.

    The task's caller fields and MCP token were set by the worker from the
    verified token, not taken from the message body.
    """
    conversation_id = str(task.payload.get("conversation_id") or current_turn()[0])
    content, replies, context_labels, memories = await answer_with_memory(
        str(task.payload.get("prompt", "")),
        caller_oid=task.caller_oid,
        caller_groups=task.caller_groups,
        mcp_token=task.mcp_token,
        conversation_id=conversation_id,
    )
    # Each specialist's own reply, for the conversation history (labelled and
    # stored separately by the inbox worker, never blended), and the labels of
    # the context the answer drew on (taint), and the memory items it used
    # (shown to the user).
    return {
        "content": content,
        "agent_replies": replies,
        "context_labels": context_labels.to_dict(),
        "memories": memories,
    }


async def answer(prompt: str, *, caller_oid: str, caller_groups: list[str], mcp_token: str) -> str:
    """Route the prompt, fan out to the specialists, and aggregate their answers."""
    content, _ = await answer_with_replies(
        prompt, caller_oid=caller_oid, caller_groups=caller_groups, mcp_token=mcp_token
    )
    return content


async def answer_with_replies(
    prompt: str, *, caller_oid: str, caller_groups: list[str], mcp_token: str
) -> tuple[str, list[dict]]:
    """The answer without conversation context, and each specialist's reply."""
    content, replies, _ = await answer_with_context(
        prompt, caller_oid=caller_oid, caller_groups=caller_groups, mcp_token=mcp_token
    )
    return content, replies


async def _questions(
    prompt: str,
    targets: list[str],
    loaded: context.Loaded,
    caller_groups: list[str],
    aggregation: context.Context,
    aggregation_question: tuple[str, Labels],
    llm: AoaiClient,
) -> dict[str, tuple[str, Labels]]:
    """Each target's own question, rewritten from the context it may receive."""
    questions: dict[str, tuple[str, Labels]] = {}
    for target in targets:
        dest = destination(target)
        ctx = context.assemble(target, loaded, caller_groups)
        if ctx.empty:
            question = (prompt, Labels(USER))
        elif ctx.keys == aggregation.keys and not dest.external:
            question = aggregation_question  # same pieces: same rewrite
        else:
            question = await context.rewrite(prompt, ctx, dest, llm)
        # Taint check before anything is published (plan L2).
        if not may_send(question[1], dest):
            security_event(
                "context_withheld",
                f"Rewrite for '{target}' exceeded its maximum sensitivity",
                target=target,
                sensitivity=question[1].sensitivity,
            )
            question = (prompt, Labels(USER))
        questions[target] = question
        # No text: whether context changed the question (test.sh 6.39 reads it).
        logger.info(
            "Question for %s: %s (context pieces: %d)",
            target,
            "as is" if question[0] == prompt else "rewritten",
            len(ctx.keys),
        )
    return questions


async def answer_with_context(
    prompt: str,
    *,
    caller_oid: str,
    caller_groups: list[str],
    mcp_token: str,
    conversation_id: str = "",
) -> tuple[str, list[dict], Labels]:
    """The final answer, each specialist's reply, and the labels of the context used."""
    content, replies, used, _ = await answer_with_memory(
        prompt,
        caller_oid=caller_oid,
        caller_groups=caller_groups,
        mcp_token=mcp_token,
        conversation_id=conversation_id,
    )
    return content, replies, used


async def answer_with_memory(
    prompt: str,
    *,
    caller_oid: str,
    caller_groups: list[str],
    mcp_token: str,
    conversation_id: str = "",
) -> tuple[str, list[dict], Labels, list[str]]:
    """The final answer, each specialist's reply, the labels of the context used,
    and the memory items the answer drew on.

    A reply is {"agent", "question", "question_labels", "content",
    "document_groups"}; document groups are None when the specialist did not
    report them (labelled at its maximum sensitivity).
    """
    llm = AoaiClient(managed_identity=True)
    loaded = await context.load(
        caller_oid, conversation_id, query=prompt, caller_groups=caller_groups, llm=llm
    )
    aggregation = context.assemble(AGGREGATION, loaded, caller_groups)
    aggregation_question = await context.rewrite(prompt, aggregation, destination(AGGREGATION), llm)
    standalone = aggregation_question[0]

    with tracer.start_as_current_span("supervisor.route") as span:
        span.set_attribute("prompt.length", len(prompt))
        span.set_attribute("context.pieces", len(aggregation.keys))
        # The router is internal: it sees the aggregation's rewrite.
        targets = await _route(standalone)
        span.set_attribute("targets", ",".join(targets))

    questions = await _questions(
        prompt, targets, loaded, caller_groups, aggregation, aggregation_question, llm
    )

    # Fan out to specialists via the async message bus
    orchestrator = WorkflowOrchestrator()
    outcome = await orchestrator.fan_out(
        prompt=prompt,
        targets=targets,
        caller_oid=caller_oid,
        caller_groups=caller_groups,
        mcp_token=mcp_token,
        prompts={t: q for t, (q, _) in questions.items()},
    )

    results = outcome["results"]
    errors = outcome["errors"]
    denied = outcome.get("denied", [])
    reported = outcome.get("document_groups") or {}
    replies = [
        {
            "agent": name,
            "question": questions.get(name, (prompt, Labels(USER)))[0],
            "question_labels": questions.get(name, (prompt, Labels(USER)))[1].to_dict(),
            "content": str(content),
            "document_groups": reported.get(name),
        }
        for name, content in results.items()
    ]
    used = aggregation.labels
    memories = aggregation.memories

    if not results:
        if denied:
            reply = _no_access_message(denied)
            if set(errors) - set(denied):
                reply += " " + GENERIC_FAILURE
            return reply, replies, used, memories
        return GENERIC_FAILURE, replies, used, memories

    # Format answers for aggregation. A denial is described plainly rather than
    # with the policy's wording (group names, internal targets).
    answers = [f"[{name}] {content}" for name, content in results.items()]
    error_context = ""
    if errors:
        error_context = "\nErrors encountered:\n" + "\n".join(
            f"[{name}] "
            + (
                f"The user does not have access to the {_assistant_name(name)}."
                if name in denied
                else str(err)
            )
            for name, err in errors.items()
        )

    # Aggregate with the LLM for a single coherent answer, with every piece of
    # context the user can currently see.
    background = f"Conversation context:\n{aggregation.text}\n\n" if aggregation.text else ""
    question = prompt if standalone == prompt else f"{prompt}\n(Standalone: {standalone})"
    try:
        final = await llm.chat(
            [
                {
                    "role": "system",
                    "content": "Synthesize the specialist answers into one helpful response. "
                    "If any specialist encountered an error, note it briefly. "
                    "Background from older conversations may be out of date: if it "
                    "conflicts with the current conversation or the answers, follow "
                    "those.",
                },
                {
                    "role": "user",
                    "content": (
                        f"{background}Question: {question}\n\nAnswers:\n"
                        + "\n".join(answers)
                        + error_context
                    ),
                },
            ]
        )
        return final, replies, used, memories
    except Exception as exc:
        # If aggregation fails, return the raw answers
        add_span_attributes({"aggregation.error": str(exc)})
        raw = "Here are the results from the specialists:\n\n" + "\n".join(answers)
        return raw, replies, used, memories


PURGE_FIRST_DELAY_SECONDS = 300
PURGE_INTERVAL_SECONDS = 24 * 3600


async def history_maintenance() -> None:
    """Once a day: delete conversations past their retention. Idempotent, so
    every replica may run it. Long-term memory is built by its own scheduled
    job (backend/memory_job), not here."""
    count = await conversation_store.purge_expired()
    logger.info("Conversation history purge: %d deleted", count)


async def purge_history_daily() -> None:
    """Run history_maintenance once a day (first after a few minutes)."""
    await asyncio.sleep(PURGE_FIRST_DELAY_SECONDS)
    while True:
        try:
            await history_maintenance()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Conversation history maintenance failed: %s", exc)
        await asyncio.sleep(PURGE_INTERVAL_SECONDS)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:  # noqa: ARG001
    """Start the inbox worker that answers the requests accepted by POST /a2a/tasks,
    and the daily history maintenance (purge)."""
    worker = InboxWorker(handle_inbox_task, agent="supervisor")
    task = asyncio.create_task(worker.start())
    purge = asyncio.create_task(purge_history_daily())
    try:
        yield
    finally:
        await worker.stop()
        task.cancel()
        purge.cancel()


app = create_agent_app(CARD, _lifespan, accept_tasks=True)
