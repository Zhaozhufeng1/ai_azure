"""Fixtures for the eval runner tests (backend/eval/stss_eval).

stss_eval is importable without installing it; Phoenix's client is imported
lazily by the runner and never needed here (fakes stand in for it).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

os.environ.setdefault("OTEL_SDK_DISABLED", "true")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "eval"))


def span(
    name: str,
    trace: str = "t1",
    span_id: str = "s1",
    **attributes: Any,
) -> dict[str, Any]:
    """A span as Phoenix's REST API returns it: the kind is a field, not an attribute."""
    kind = attributes.pop("openinference.span.kind", "UNKNOWN")
    return {
        "name": name,
        "context": {"trace_id": trace, "span_id": span_id},
        "span_kind": kind,
        "attributes": attributes,
    }


class FakeJudge:
    def __init__(self, score: float = 1.0) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.score = score

    def grade(self, rubric: str, **texts: str) -> dict[str, Any]:
        self.calls.append((rubric, texts))
        return {"label": "ok", "score": self.score, "explanation": f"{rubric} judged"}
