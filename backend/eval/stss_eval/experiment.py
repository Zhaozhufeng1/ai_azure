"""Experiments: ask the deployed agents every example of a dataset, then evaluate.

The task (run_turn) sends the question through APIM as a user would, waits
for the answer, then reads the turn's own trace in Phoenix for what the
answer cannot show: which agents the supervisor routed to, and the context
the specialists retrieved (for groundedness). The task's output, stored in
Phoenix with the experiment, is redacted.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from typing import Any

from .agent import AgentClient
from .evaluators import CODE_EVALUATORS, Evaluator, judges
from .judge import Judge
from .phoenix_api import Phoenix, attr, json_attr, kind, trace_id
from .redaction import redact_value

# Context passed to the groundedness judge, at most.
MAX_CONTEXT_CHARS = 12_000


def turn_facts(spans: list[dict[str, Any]]) -> dict[str, Any]:
    """Route, retrieved context and trace ID of a turn, from its spans."""
    route: list[str] = []
    context: list[str] = []
    trace = ""
    for span in spans:
        name = span.get("name")
        if attr(span, "stss.eval.root"):
            trace = trace_id(span)
        if name == "route":
            value = json_attr(span, "output.value")
            if isinstance(value, dict):
                route = [str(t) for t in value.get("targets") or []]
        elif name == "general" and not route:
            route = ["general"]
        elif kind(span) == "TOOL":
            output = attr(span, "output.value")
            if output:
                context.append(f"[{attr(span, 'tool.name', name)}] {output}")
    return {
        "route": route,
        "context": "\n\n".join(context)[:MAX_CONTEXT_CHARS],
        "trace_id": trace,
    }


def run_turn(agent: AgentClient, phoenix: Phoenix) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def task(input: dict[str, Any]) -> dict[str, Any]:  # noqa: A002 (Phoenix binds by name)
        result = agent.ask(str(input["question"]))
        facts = turn_facts(phoenix.turn_spans(result["turn_id"])) if result["turn_id"] else {}
        output = {**result, **facts}
        if facts.get("trace_id"):
            output["trace_url"] = phoenix.trace_url(facts["trace_id"])
        return redact_value(output)

    return task


def git_sha() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def evaluators(judge: Judge | None) -> list[Evaluator]:
    return CODE_EVALUATORS + (judges(judge) if judge else [])


def run(
    phoenix: Phoenix,
    agent: AgentClient,
    judge: Judge | None,
    dataset: str,
    label: str,
) -> dict[str, Any]:
    """Run the experiment; returns Phoenix's RanExperiment."""
    sha = git_sha()
    name = f"{dataset}-{label or sha or 'run'}"
    return phoenix.client.experiments.run_experiment(
        dataset=phoenix.client.datasets.get_dataset(dataset=dataset),
        task=run_turn(agent, phoenix),
        evaluators=evaluators(judge),
        experiment_name=name,
        experiment_description="STSS agents through APIM (stss-eval experiment)",
        experiment_metadata={"git_sha": sha, "label": label, "dataset": dataset},
        print_summary=True,
    )
