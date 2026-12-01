"""Supervisor agent: routes a user request to the right specialist(s) via async message bus.

- Accepts the user prompt (from the chatbot, via APIM) asynchronously: POST
  /a2a/tasks queues it on Service Bus and returns 202; GET /a2a/tasks/{id}
  returns the answer (stss_shared.agent_app, task_intake).
- Its inbox worker takes the queued request off the supervisor-inbox subscription.
- Builds short-term context per destination from the caller's own labelled
  history (stss_shared.context): each specialist, and the aggregation, gets
  its own standalone rewrite of the message, from the pieces it may receive.
- Uses the LLM to decide which specialist(s) to delegate to: hr (internal
  policy), research (complex or current questions), or none, in which case it
  answers a simple general question itself (route supervisor:general).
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
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from stss_kill_switch import KillSwitchEngaged, enforce, this_agent
from stss_shared import context, conversation_store, eval_tracing, registry
from stss_shared.a2a import AgentCard, AgentSkill
from stss_shared.agent_app import create_agent_app
from stss_shared.aoai_client import AoaiClient
from stss_shared.clock import today_line
from stss_shared.config import get_settings
from stss_shared.labels import AGGREGATION, USER, Labels, destination, may_send
from stss_shared.message_bus import TaskMessage, WorkflowOrchestrator
from stss_shared.task_intake import InboxWorker
from stss_shared.telemetry import add_span_attributes, get_tracer, security_event
from stss_shared.turn_context import current_turn

settings = get_settings()
logger = logging.getLogger(__name__)
tracer = get_tracer("supervisor")

CARD = AgentCard(
    name="supervisor",
    description="Answers simple general questions and orchestrates specialists for HR "
    "and research questions.",
    url="/",
    skills=[
        AgentSkill(id="route", name="Route", description="Route requests to specialists."),
        AgentSkill(id="aggregate", name="Aggregate", description="Combine specialist answers."),
        AgentSkill(id="general", name="General", description="Answer simple general questions."),
    ],
)

# The supervisor's own answer to simple general questions (no specialist, no
# tools). Governed like a specialist: its own label policy entry (general
# only), its own kill switch route supervisor:general, RoutedTo=general.
GENERAL = "general"

# The router prompt's line for the supervisor's own general answers. The
# specialists' lines come from the agent registry (infra/agents.yaml, route).
GENERAL_ROUTE = (
    "- general: a simple question you can answer reliably from general knowledge "
    "in a few sentences: greetings and small talk, today's date or day of the week, "
    "definitions, simple arithmetic or unit conversions, well-known facts that do "
    "not change, and questions about this conversation or this assistant."
)


def _specialists() -> tuple[str, ...]:
    """The registered specialists (infra/agents.yaml), in fan-out order."""
    return registry.specialists()


def _router_system() -> str:
    """The router's system prompt, built from the agent registry."""
    names = _specialists()
    lines = [
        "You route a user request. Reply with a comma-separated subset of: "
        f"{', '.join((GENERAL, *names))}.",
        GENERAL_ROUTE,
    ]
    for name in names:
        entry = registry.get(name)
        lines.append(f"- {name}: {entry.route if entry else ''}")
    rules = []
    if len(names) > 1:
        rules.append(f"You may choose {', '.join(names[:-1])} and {names[-1]} together.")
    rules.append("Use general only on its own.")
    fallback = [n for n in names if (e := registry.get(n)) and e.route_fallback]
    if fallback:
        rules.append(f"If unsure between general and {fallback[0]}, choose {fallback[0]}.")
    lines.append(" ".join(rules))
    return "\n".join(lines)


GENERAL_SYSTEM = (
    "You are the STSS assistant answering a simple general question directly. "
    "Answer briefly and accurately from general knowledge and the conversation "
    "context. Do not invent company-internal facts (policies, people, figures): if "
    "the question needs them, say the HR assistant can answer HR policy questions. "
    "If the question needs current or detailed information you do not have, say so "
    "and suggest asking for research."
)

GENERIC_FAILURE = "I encountered an issue while processing your request. Please try again later."
GENERAL_UNAVAILABLE = (
    "I can't answer general questions right now. "
    "I can still help with HR policy and research questions."
)


def _assistant_name(target: str) -> str:
    entry = registry.get(target)
    return entry.display_name if entry else f"{target} assistant"


def _no_access_message(denied: list[str]) -> str:
    """Reply when the delegation policy refused every specialist the question needs."""
    names = " or the ".join(_assistant_name(t) for t in denied)
    return (
        "I encountered an issue while processing your request because you lack "
        f"permission or access to the {names}. "
        "Contact your administrator if you need access."
    )


def _parse_route(decision: str) -> list[str]:
    """The router's reply as targets: specialists, else ["general"].

    A specialist wins over general (its answer is grounded); a reply naming
    nothing known (e.g. "none") is a general question, never a silent default
    to a specialist that would search documents for it.
    """
    names = _specialists()
    pattern = r"\b(?:" + "|".join(re.escape(n) for n in (GENERAL, *names)) + r")\b"
    chosen = set(re.findall(pattern, str(decision or "").lower()))
    specialists = [c for c in names if c in chosen]
    return specialists or [GENERAL]


async def _route(prompt: str) -> list[str]:
    """Targets for `prompt`; [] when the router itself fails (fail closed)."""
    # /openai admits only the Agent app role: the supervisor's own identity.
    llm = AoaiClient(managed_identity=True)
    try:
        # No temperature/max_tokens: GPT-5-family (reasoning) models reject
        # max_tokens and any non-default temperature with a 400, and
        # max_completion_tokens also caps hidden reasoning tokens, so a small
        # cap can return an empty answer.
        decision = await llm.chat(
            [
                {"role": "system", "content": f"{_router_system()}\n{today_line()}"},
                {"role": "user", "content": prompt},
            ],
        )
    except Exception as exc:
        # No guess: the answer would be routed blind. The user is told to retry.
        add_span_attributes({"routing.error": str(exc)})
        logger.warning("Routing failed, not answering: %s", exc)
        return []
    return _parse_route(decision)


async def _answer_general(
    prompt: str,
    loaded: context.Loaded,
    caller_groups: list[str],
    caller_oid: str,
    llm: AoaiClient,
) -> tuple[str, list[dict], Labels]:
    """The supervisor's own answer to a simple general question.

    Context: only the pieces the "general" destination may receive (its label
    policy: general sensitivity only). The answer is stored as the reply of
    agent "general", so follow-ups can use it and it carries general labels.
    Kill switch: route supervisor:general (or the supervisor agent) declines.
    """
    me = this_agent("supervisor")
    try:
        await enforce("general", agent=me, route=f"{me}:{GENERAL}", caller_oid=caller_oid)
    except KillSwitchEngaged:
        return GENERAL_UNAVAILABLE, [], Labels(USER)

    ctx = context.assemble(GENERAL, loaded, caller_groups)
    background = f"Conversation context:\n{ctx.text}\n\n" if ctx.text else ""
    try:
        content = await llm.chat(
            [
                {"role": "system", "content": f"{GENERAL_SYSTEM}\n{today_line()}"},
                {"role": "user", "content": f"{background}Question: {prompt}"},
            ]
        )
    except Exception as exc:  # noqa: BLE001
        add_span_attributes({"general.error": str(exc)})
        logger.warning("General answer failed: %s", exc)
        return GENERIC_FAILURE, [], Labels(USER)
    content = str(content or "").strip()
    if not content:
        return GENERIC_FAILURE, [], Labels(USER)
    reply = {
        "agent": GENERAL,
        "question": prompt,
        "question_labels": ctx.labels.to_dict(),
        "content": content,
        # No documents: labelled with the policy's default (general).
        "document_groups": [],
    }
    return content, [reply], ctx.labels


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
    if content == GENERIC_FAILURE:
        # No answer at all (routing failed, the general answer failed, or every
        # specialist failed without a denial): the task fails, so the task
        # store, the turn's outcome and the audit envelope say so instead of
        # recording the apology as a completed answer. The user sees the same
        # text (task_intake: status failed, error GENERIC_FAILURE).
        return {"error": "no answer: routing or every specialist failed"}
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
        # Eval platform: the routing decision (evaluated against expected routes).
        eval_tracing.mark(span, eval_tracing.CHAIN, name="route")
        eval_tracing.set_input(span, standalone)
        # The router is internal: it sees the aggregation's rewrite.
        targets = await _route(standalone)
        span.set_attribute("targets", ",".join(targets))
        eval_tracing.set_output(span, {"targets": targets})

    if not targets:
        return GENERIC_FAILURE, [], Labels(USER), []
    if targets == [GENERAL]:
        with tracer.start_as_current_span("supervisor.general") as span:
            eval_tracing.mark(span, eval_tracing.CHAIN, name="general")
            eval_tracing.set_input(span, prompt)
            content, replies, used = await _answer_general(
                prompt, loaded, caller_groups, caller_oid, llm
            )
            eval_tracing.set_output(span, content)
        return content, replies, used, []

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
                    f"those.\n{today_line()}",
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
