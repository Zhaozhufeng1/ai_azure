"""Redaction of secrets and personal data from text before it is logged.

Prompts and answers are logged (to the console, Application Insights and so
Log Analytics / Sentinel) only after passing through `redact()`. It removes:

  - bearer tokens and JWTs (never log credentials),
  - email addresses, US SSNs, payment card numbers and phone numbers,

and truncates the result. This is best-effort pattern matching, not a DLP
service: names and free-text personal details are not detected.
"""

from __future__ import annotations

import re

# Application Insights keeps at most 8192 characters of a logged property;
# 8000 leaves room for the truncation note.
MAX_LOGGED_CHARS = 8000

# Order matters: credentials first, then card numbers before the looser
# phone pattern would claim their digits.
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]*"), "[JWT]"),
    (re.compile(r"(?i)\bbearer\s+[\w\-.~+/]+=*"), "Bearer [REDACTED]"),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[EMAIL]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[SSN]"),
    (re.compile(r"\b(?:\d[ -]?){12,18}\d\b"), "[CARD]"),
    (re.compile(r"(?:\+\d{1,3}[\s.-]?)?\(?\b\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b"), "[PHONE]"),
]


def redact(text: str | None, max_chars: int = MAX_LOGGED_CHARS) -> str:
    """Return `text` with secrets and personal data masked, truncated to `max_chars`."""
    if not text:
        return ""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    if len(text) > max_chars:
        text = text[:max_chars] + f"... [truncated {len(text) - max_chars} chars]"
    return text
