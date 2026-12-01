"""Everything the eval runner sends to Phoenix is redacted first.

Datasets (questions, references), experiment outputs (the agents' answers)
and evaluator explanations go through stss_shared.redaction.redact(), the
same function the agents use for their traces (stss_shared.eval_tracing).
"""

from __future__ import annotations

from typing import Any

from stss_shared.eval_tracing import MAX_TRACE_TEXT_CHARS
from stss_shared.redaction import redact

# Keys whose values are identifiers, kept as they are.
_VERBATIM_KEYS = frozenset({"id", "turn_id", "trace_id", "span_id", "task_id", "status"})


def redact_text(text: str) -> str:
    return redact(text, max_chars=MAX_TRACE_TEXT_CHARS)


def redact_value(value: Any, key: str = "") -> Any:
    """`value` with every string in it redacted (dicts and lists recursively)."""
    if key in _VERBATIM_KEYS:
        return value
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(v) for v in value]
    return value
