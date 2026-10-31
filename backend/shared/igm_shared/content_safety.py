"""Content Safety moderation client.

Calls Azure AI Content Safety directly to moderate user prompts and agent
responses. Returns a moderation verdict with severity levels.

Authentication:
  - Azure: the service's managed identity (Cognitive Services User role on the
    Content Safety account).
  - Local dev: CONTENT_SAFETY_KEY, if set.

Moderation fails closed: if Content Safety rejects our credentials, content is
blocked rather than silently passed through unmoderated.
"""

from __future__ import annotations

import asyncio
from enum import Enum
from typing import Any

import httpx

from .config import get_settings

_COGNITIVE_SERVICES_SCOPE = "https://cognitiveservices.azure.com/.default"
_credential: Any = None


async def _auth_headers() -> dict[str, str]:
    s = get_settings()
    if s.content_safety_key:
        return {"Ocp-Apim-Subscription-Key": s.content_safety_key}
    global _credential
    if _credential is None:
        # Sync credential (the aio variant needs aiohttp); reused for its token cache.
        from azure.identity import DefaultAzureCredential

        _credential = DefaultAzureCredential()
    token = await asyncio.to_thread(_credential.get_token, _COGNITIVE_SERVICES_SCOPE)
    return {"Authorization": f"Bearer {token.token}"}


def format_categories(categories: Any) -> str:
    """Flagged categories for logs: "Hate:4,Violence:2" (dict) or "Hate,Violence" (list)."""
    if isinstance(categories, dict):
        return ",".join(f"{name}:{severity}" for name, severity in categories.items())
    return ",".join(str(name) for name in categories or [])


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


async def moderate_text(text: str) -> ModerationResult:
    """Moderate text content using Azure AI Content Safety.

    In local dev (no CONTENT_SAFETY_ENDPOINT), it returns SAFE for all content.
    """
    s = get_settings()

    if not s.content_safety_endpoint:
        # Local dev mode: skip moderation
        return ModerationResult(approved=True)

    url = f"{s.content_safety_endpoint}/contentsafety/text:analyze?api-version=2024-02-15-preview"

    headers = {"Content-Type": "application/json", **(await _auth_headers())}

    payload = {
        "text": text,
        "categories": ["Hate", "Sexual", "SelfHarm", "Violence"],
        "outputType": "FourSeverityLevels",
    }

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code in (401, 403):
            # Fail closed: unmoderated content must not pass through silently.
            return ModerationResult(
                approved=False,
                reason=f"Content safety unavailable (authentication failed: {resp.status_code})",
            )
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
