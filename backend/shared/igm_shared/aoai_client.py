"""Client for calling Azure AI Foundry (OpenAI) models *through APIM*.

Every LLM call is routed via the APIM gateway so it is authenticated,
rate-limited, logged, and metered centrally.

Includes OpenTelemetry tracing for token usage monitoring.
"""

from __future__ import annotations

from typing import Any

import httpx

from .config import get_settings
from .telemetry import get_tracer


class AoaiClient:
    """Minimal chat-completions client that targets the APIM gateway."""

    def __init__(self, bearer_token: str | None = None) -> None:
        self._settings = get_settings()
        self._token = bearer_token
        self._tracer = get_tracer("aoai-client")

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._settings.apim_subscription_key:
            headers["Ocp-Apim-Subscription-Key"] = self._settings.apim_subscription_key
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> str:
        s = self._settings
        url = (
            f"{s.apim_base_url}/openai/deployments/{s.chat_deployment}"
            f"/chat/completions?api-version={s.aoai_api_version}"
        )
        payload = {"messages": messages, **kwargs}

        with self._tracer.start_as_current_span("llm.chat") as span:
            span.set_attribute("llm.deployment", s.chat_deployment)
            span.set_attribute("llm.api_version", s.aoai_api_version)
            span.set_attribute("llm.messages.count", len(messages))

            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.post(url, headers=self._headers(), json=payload)
                resp.raise_for_status()
                data = resp.json()

            # Record token usage for cost monitoring
            usage = data.get("usage", {})
            if usage:
                span.set_attribute("llm.tokens.prompt", usage.get("prompt_tokens", 0))
                span.set_attribute("llm.tokens.completion", usage.get("completion_tokens", 0))
                span.set_attribute("llm.tokens.total", usage.get("total_tokens", 0))

        return data["choices"][0]["message"]["content"]

    async def embed(self, text: str) -> list[float]:
        s = self._settings
        url = (
            f"{s.apim_base_url}/openai/deployments/{s.embedding_deployment}"
            f"/embeddings?api-version={s.aoai_api_version}"
        )

        with self._tracer.start_as_current_span("llm.embed") as span:
            span.set_attribute("llm.deployment", s.embedding_deployment)
            span.set_attribute("llm.input_length", len(text))

            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.post(url, headers=self._headers(), json={"input": text})
                resp.raise_for_status()
                data = resp.json()

            usage = data.get("usage", {})
            if usage:
                span.set_attribute("llm.tokens.total", usage.get("total_tokens", 0))

        return data["data"][0]["embedding"]
