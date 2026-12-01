"""The current date for LLM prompts.

Models do not reliably know today's date: without it, a date question is
answered from whatever the model service happens to supply (or guessed). Every
prompt that may need it states it explicitly instead.
"""

from __future__ import annotations

from datetime import UTC, datetime


def today_line(now: datetime | None = None) -> str:
    """One prompt line with today's date in UTC, e.g. 'Current date (UTC): 2026-11-17 (Tuesday).'"""
    now = now or datetime.now(UTC)
    return f"Current date (UTC): {now:%Y-%m-%d} ({now:%A})."
