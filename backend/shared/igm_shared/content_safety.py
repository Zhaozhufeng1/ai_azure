"""Content Safety moderation client.

Calls Azure AI Content Safety (via APIM) to moderate user prompts and
agent responses. Returns a moderation verdict with severity levels.

The APIM gateway proxies requests to Content Safety and injects the
API key from its named values.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

import httpx

from .config import get_settings


class ModerationSeverity(Enum):
    SAFE = 0
    LOW = 1
    MEDIUM = 2
    HIGH = 3


class ModerationResult:
    """Result of a content safety check."""

    def __init__(
        self,
        approved: bool,
        severity: ModerationSeverity = ModerationSeverity.SAFE,
        categories: dict[str, Any] | None = None,
        reason: str = "",
    ) -> None:
        self.approved = approved
        self.severity = severity
        self.categories = categories or {}
        self.reason = reason


async def moderate_text(text: str, bearer_token: str | None = None) -> ModerationResult:
    """Moderate text content using Azure AI Content Safety.

    In production, this calls the Content Safety endpoint via APIM.
    In local dev, it returns SAFE for all content.
    """
    s = get_settings()

    if not s.content_safety_endpoint:
        # Local dev mode: skip moderation
        return ModerationResult(approved=True)

    url = f"{s.content_safety_endpoint}/contentsafety/text:analyze?api-version=2024-02-15-preview"

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Ocp-Apim-Subscription-Key": s.apim_subscription_key,
    }
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"

    payload = {
        "text": text,
        "categories": ["Hate", "Sexual", "SelfHarm", "Violence"],
        "outputType": "FourSeverityLevels",
    }

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code == 401 or resp.status_code == 403:
            # Auth issue — fail open for pilot (log and allow)
            return ModerationResult(approved=True, reason="Auth skipped")
        resp.raise_for_status()
        data = resp.json()

    # Analyze severity across all categories
    max_severity = ModerationSeverity.SAFE
    categories = {}
    for cat_result in data.get("categoriesAnalysis", []):
        category = cat_result.get("category", "")
        severity = cat_result.get("severity", 0)
        categories[category] = severity
        if severity > max_severity.value:
            max_severity = ModerationSeverity(severity)

    # Block MEDIUM or HIGH severity content
    approved = max_severity.value < ModerationSeverity.MEDIUM.value
    reason = ""
    if not approved:
        flagged = [k for k, v in categories.items() if v >= ModerationSeverity.MEDIUM.value]
        reason = f"Content blocked: {', '.join(flagged)}"

    return ModerationResult(
        approved=approved,
        severity=max_severity,
        categories=categories,
        reason=reason,
    )
