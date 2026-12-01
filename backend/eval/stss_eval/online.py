"""Online evals: LLM-judge recent production turns and annotate them in Phoenix.

For each completed turn since the window start (its root agent span) that
does not have our annotation yet: helpfulness, and groundedness when the
turn retrieved context. The judge reads the trace's redacted texts; the
annotations (annotator LLM, identifier stss-eval) sit on the root span, next
to the users' thumbs (user_feedback, on the trace).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from .experiment import turn_facts
from .judge import Judge
from .phoenix_api import Phoenix, attr, span_id, trace_id

NAMES = ("helpfulness", "groundedness")


def annotate_recent(
    phoenix: Phoenix, judge: Judge, since: datetime, limit: int, dry_run: bool = False
) -> dict[str, dict[str, float]]:
    """Judge and annotate; returns {evaluator: {count, mean_score}} for the report."""
    roots = [r for r in phoenix.root_spans(since, limit) if attr(r, "stss.outcome") == "completed"]
    done = phoenix.annotated_span_ids([span_id(r) for r in roots], "helpfulness")
    todo = [r for r in roots if span_id(r) not in done]
    by_trace: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for span in phoenix.trace_spans([trace_id(r) for r in todo]):
        by_trace[trace_id(span)].append(span)

    scores: dict[str, list[float]] = defaultdict(list)
    for root in todo:
        question = str(attr(root, "input.value") or "")
        answer = str(attr(root, "output.value") or "")
        context = turn_facts(by_trace.get(trace_id(root), []))["context"]
        results = {"helpfulness": judge.grade("helpfulness", question=question, answer=answer)}
        if context:
            results["groundedness"] = judge.grade(
                "groundedness", question=question, context=context, answer=answer
            )
        for name, result in results.items():
            scores[name].append(float(result["score"]))
            if not dry_run:
                phoenix.annotate_span(span_id(root), name, result)
    return {
        name: {"count": len(values), "mean_score": sum(values) / len(values)}
        for name, values in scores.items()
        if values
    }
