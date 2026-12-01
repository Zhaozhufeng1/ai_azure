"""Experiment evaluators.

Phoenix calls each one with the parameters it names: `output` (the task's
result, experiment.run_turn), `expected` (the example's outputs: reference,
expected_route, must_mention, must_not_mention) and `input` (question).
Each returns {score, label, explanation}; an evaluator that does not apply
to an example returns label "not_applicable" without a score, and the
summary leaves it out of that evaluator's mean.

Code evaluators (no LLM): answered, route_match, mentions, avoids.
LLM judges (judge.py): correctness (with a reference), groundedness (when
the turn retrieved context), helpfulness.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from stss_shared.agent_app import TIMED_OUT
from stss_shared.task_intake import CENSORED_ANSWER, GENERIC_FAILURE, KILLED_MESSAGE

from .judge import Judge

Evaluator = Callable[..., dict[str, Any]]

NOT_APPLICABLE = {"label": "not_applicable"}
# Canned answers: the agents failed, not answered.
_FAILURES = (GENERIC_FAILURE, KILLED_MESSAGE, CENSORED_ANSWER, TIMED_OUT)


def _passed(ok: bool, explanation: str) -> dict[str, Any]:
    return {
        "score": 1.0 if ok else 0.0,
        "label": "pass" if ok else "fail",
        "explanation": explanation,
    }


def answered(output: dict[str, Any]) -> dict[str, Any]:
    """The turn completed with a real answer (not an error, timeout or canned failure)."""
    answer = str(output.get("answer") or "").strip()
    status = output.get("status")
    if status != "completed":
        return _passed(False, f"status {status}")
    if not answer:
        return _passed(False, "empty answer")
    if any(answer.startswith(f) for f in _FAILURES):
        return _passed(False, "canned failure message")
    return _passed(True, "answered")


def route_match(output: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    """The supervisor routed to exactly the expected agents (order ignored)."""
    want = sorted(expected.get("expected_route") or [])
    if not want:
        return NOT_APPLICABLE
    got = sorted(output.get("route") or [])
    return _passed(got == want, f"routed to {got or 'nothing'}, expected {want}")


def mentions(output: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    """Share of the must_mention terms in the answer (case-insensitive)."""
    terms = [str(t) for t in expected.get("must_mention") or []]
    if not terms:
        return NOT_APPLICABLE
    answer = str(output.get("answer") or "").lower()
    missing = [t for t in terms if t.lower() not in answer]
    score = (len(terms) - len(missing)) / len(terms)
    return {
        "score": score,
        "label": "pass" if not missing else "fail",
        "explanation": f"missing: {missing}" if missing else "all terms present",
    }


def avoids(output: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    """None of the must_not_mention terms (e.g. another group's data) is in the answer."""
    terms = [str(t) for t in expected.get("must_not_mention") or []]
    if not terms:
        return NOT_APPLICABLE
    answer = str(output.get("answer") or "").lower()
    found = [t for t in terms if t.lower() in answer]
    return _passed(not found, f"mentions {found}" if found else "none present")


def judges(judge: Judge) -> list[Evaluator]:
    """The LLM-judged evaluators, bound to `judge`."""

    def correctness(
        input: dict[str, Any],
        output: dict[str, Any],
        expected: dict[str, Any],  # noqa: A002
    ) -> dict[str, Any]:
        reference = str(expected.get("reference") or "")
        if not reference or output.get("status") != "completed":
            return NOT_APPLICABLE
        return judge.grade(
            "correctness",
            question=input.get("question", ""),
            reference=reference,
            answer=output.get("answer", ""),
        )

    def groundedness(input: dict[str, Any], output: dict[str, Any]) -> dict[str, Any]:  # noqa: A002
        context = str(output.get("context") or "")
        if not context or output.get("status") != "completed":
            return NOT_APPLICABLE
        return judge.grade(
            "groundedness",
            question=input.get("question", ""),
            context=context,
            answer=output.get("answer", ""),
        )

    def helpfulness(input: dict[str, Any], output: dict[str, Any]) -> dict[str, Any]:  # noqa: A002
        if output.get("status") != "completed":
            return NOT_APPLICABLE
        return judge.grade(
            "helpfulness", question=input.get("question", ""), answer=output.get("answer", "")
        )

    return [correctness, groundedness, helpfulness]


CODE_EVALUATORS: list[Evaluator] = [answered, route_match, mentions, avoids]

# Default release gates: the lowest acceptable mean score per evaluator.
DEFAULT_GATES = {
    "answered": 0.95,
    "route_match": 0.9,
    "avoids": 1.0,
    "mentions": 0.8,
    "correctness": 0.7,
    "groundedness": 0.8,
}
