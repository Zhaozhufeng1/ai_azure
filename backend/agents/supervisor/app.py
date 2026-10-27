"""Supervisor agent: routes a user request to the right specialist(s) via A2A.

- Receives the user prompt (from the chatbot, via APIM).
- Uses the LLM to decide which specialist(s) to delegate to.
- Calls specialists over A2A (with OBO token exchange), then aggregates a final answer.
- Includes content safety moderation, rate limiting, and telemetry.
"""

from __future__ import annotations

import uuid

from igm_shared.a2a import A2AClient, A2AMessage, A2ATaskRequest, AgentCard, AgentSkill
from igm_shared.agent_app import create_agent_app
from igm_shared.aoai_client import AoaiClient
from igm_shared.auth import CallerContext
from igm_shared.config import get_settings
from igm_shared.telemetry import add_span_attributes, get_tracer

settings = get_settings()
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


async def _route(prompt: str, token: str) -> list[str]:
    llm = AoaiClient(bearer_token=token)
    try:
        decision = await llm.chat(
            [
                {"role": "system", "content": ROUTER_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            temperature=0,
            max_tokens=50,
        )
        chosen = [p.strip().lower() for p in decision.split(",")]
        result = [c for c in chosen if c in {"hr", "research"}]
        return result or ["hr"]  # Default to HR if no clear match
    except Exception as exc:
        # If routing fails, default to HR specialist
        add_span_attributes({"routing.error": str(exc)})
        return ["hr"]


async def handle(request: A2ATaskRequest, caller: CallerContext) -> str:
    prompt = request.message.content
    token = caller.raw_token

    with tracer.start_as_current_span("supervisor.route") as span:
        span.set_attribute("prompt.length", len(prompt))
        targets = await _route(prompt, token)
        span.set_attribute("targets", ",".join(targets))

    peers = {
        "research": (settings.specialist_research_url, "research"),
        "hr": (settings.specialist_hr_url, "hr"),
    }

    answers: list[str] = []
    errors: list[str] = []

    for name in targets:
        url, target_agent = peers[name]
        try:
            # Use OBO token exchange: exchange the user's token for a token
            # targeting the specialist agent's app role.
            client = A2AClient(url, bearer_token=token, target_agent=target_agent)
            resp = await client.send_task(
                A2ATaskRequest(
                    task_id=str(uuid.uuid4()),
                    message=A2AMessage(content=prompt),
                    caller_oid=caller.oid,
                    caller_groups=caller.groups,
                )
            )
            answers.append(f"[{name}] {resp.content}")
        except Exception as exc:
            error_msg = f"[{name}] Error: {exc!s}"
            errors.append(error_msg)
            add_span_attributes({f"error.{name}": str(exc)})

    if not answers:
        return (
            "I encountered an issue while processing your request. "
            "Please try again later."
        )

    # If there were errors, include them in the context
    error_context = ""
    if errors:
        error_context = "\nErrors encountered:\n" + "\n".join(errors)

    # Aggregate with the LLM for a single coherent answer.
    llm = AoaiClient(bearer_token=token)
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
                        f"Question: {prompt}\n\n"
                        f"Answers:\n" + "\n".join(answers) + error_context
                    ),
                },
            ]
        )
        return final
    except Exception as exc:
        # If aggregation fails, return the raw answers
        add_span_attributes({"aggregation.error": str(exc)})
        return (
            "Here are the results from the specialists:\n\n" + "\n".join(answers)
        )


app = create_agent_app(CARD, handle)
