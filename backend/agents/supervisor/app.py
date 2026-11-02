"""Supervisor agent: routes a user request to the right specialist(s) via async message bus.

- Receives the user prompt (from the chatbot, via APIM).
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

import logging

from igm_shared.a2a import A2ATaskRequest, AgentCard, AgentSkill
from igm_shared.agent_app import create_agent_app
from igm_shared.aoai_client import AoaiClient
from igm_shared.auth import CallerContext
from igm_shared.config import get_settings
from igm_shared.message_bus import WorkflowOrchestrator
from igm_shared.telemetry import add_span_attributes, get_tracer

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


async def handle(request: A2ATaskRequest, caller: CallerContext) -> str:
    prompt = request.message.content
    token = caller.raw_token

    with tracer.start_as_current_span("supervisor.route") as span:
        span.set_attribute("prompt.length", len(prompt))
        targets = await _route(prompt)
        span.set_attribute("targets", ",".join(targets))

    # Fan out to specialists via the async message bus
    orchestrator = WorkflowOrchestrator()
    outcome = await orchestrator.fan_out(
        prompt=prompt,
        targets=targets,
        caller_oid=caller.oid,
        caller_groups=caller.groups,
        bearer_token=token,
    )

    results = outcome["results"]
    errors = outcome["errors"]

    if not results:
        return "I encountered an issue while processing your request. Please try again later."

    # Format answers for aggregation
    answers = [f"[{name}] {content}" for name, content in results.items()]
    error_context = ""
    if errors:
        error_context = "\nErrors encountered:\n" + "\n".join(
            f"[{name}] {err}" for name, err in errors.items()
        )

    # Aggregate with the LLM for a single coherent answer.
    llm = AoaiClient(managed_identity=True)
    try:
        final = await llm.chat(
            [
                {
                    "role": "system",
                    "content": "Synthesize the specialist answers into one helpful response. "
                    "If any specialist encountered an error, note it briefly.",
                },
                {
                    "role": "user",
                    "content": (
                        f"Question: {prompt}\n\nAnswers:\n" + "\n".join(answers) + error_context
                    ),
                },
            ]
        )
        return final
    except Exception as exc:
        # If aggregation fails, return the raw answers
        add_span_attributes({"aggregation.error": str(exc)})
        return "Here are the results from the specialists:\n\n" + "\n".join(answers)


app = create_agent_app(CARD, handle)
