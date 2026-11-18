"""Client for calling Azure AI Foundry (OpenAI) models *through APIM*.

Every LLM call is routed via the APIM gateway so it is authenticated
(Agent app role) and logged centrally.

Includes OpenTelemetry tracing and token/latency metrics (AppMetrics
llm.tokens.* and llm.request.duration) for cost and performance monitoring.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
from igm_kill_switch import enforce, this_agent

from . import eval_tracing
from .azure_auth import azure_token
from .config import get_settings
from .telemetry import get_tracer, record_llm_usage


def _elapsed_ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


async def _managed_identity_token(scope: str) -> str:
    return await azure_token(scope)


class AoaiClient:
    """Minimal chat-completions client that targets the APIM gateway.

    APIM /openai accepts only tokens for the agents API that carry the `Agent`
    app role (no subscription key). Agents use `managed_identity=True`: their own
    managed identity token. Ingestion passes `bearer_token`: a token for an
    identity assigned the role (the GitHub deploy identity, or an operator).
    """

    def __init__(self, bearer_token: str | None = None, managed_identity: bool = False) -> None:
        self._settings = get_settings()
        self._token = bearer_token
        self._managed_identity = managed_identity
        self._tracer = get_tracer("aoai-client")

    async def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        token = self._token
        # No tenant means local dev, where no managed identity exists.
        if self._managed_identity and self._settings.tenant_id:
            token = await _managed_identity_token(f"{self._settings.api_audience}/.default")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> str:
        s = self._settings
        url = (
            f"{s.apim_base_url}/openai/deployments/{s.chat_deployment}"
            f"/chat/completions?api-version={s.aoai_api_version}"
        )
        payload = {"messages": messages, **kwargs}
        # Kill switch: this agent or the model (APIM enforces both as well).
        await enforce("aoai_client", agent=this_agent(), model=s.chat_deployment)

        with self._tracer.start_as_current_span("llm.chat") as span:
            span.set_attribute("llm.deployment", s.chat_deployment)
            span.set_attribute("llm.api_version", s.aoai_api_version)
            span.set_attribute("llm.messages.count", len(messages))
            # The eval platform's view of the call (redacted; never in App Insights).
            eval_tracing.mark(span, eval_tracing.LLM)
            eval_tracing.set_llm_request(span, s.chat_deployment, messages, kwargs)

            started = time.perf_counter()
            try:
                async with httpx.AsyncClient(timeout=60) as client:
                    resp = await client.post(url, headers=await self._headers(), json=payload)
                    resp.raise_for_status()
                    data = resp.json()
            except Exception:
                record_llm_usage("chat", s.chat_deployment, None, _elapsed_ms(started), False)
                raise

            # Record token usage for cost monitoring
            usage = data.get("usage", {})
            record_llm_usage("chat", s.chat_deployment, usage, _elapsed_ms(started), True)
            if usage:
                span.set_attribute("llm.tokens.prompt", usage.get("prompt_tokens", 0))
                span.set_attribute("llm.tokens.completion", usage.get("completion_tokens", 0))
                span.set_attribute("llm.tokens.total", usage.get("total_tokens", 0))
            content = data["choices"][0]["message"]["content"]
            eval_tracing.set_llm_response(span, content, usage)

        return content

    async def embed(self, text: str) -> list[float]:
        s = self._settings
        url = (
            f"{s.apim_base_url}/openai/deployments/{s.embedding_deployment}"
            f"/embeddings?api-version={s.aoai_api_version}"
        )
        await enforce("aoai_client", agent=this_agent(), model=s.embedding_deployment)

        with self._tracer.start_as_current_span("llm.embed") as span:
            span.set_attribute("llm.deployment", s.embedding_deployment)
            span.set_attribute("llm.input_length", len(text))
            # The text only: an embedding vector is no use to an evaluator.
            eval_tracing.mark(span, eval_tracing.EMBEDDING)
            span.set_attribute("embedding.model_name", s.embedding_deployment)
            eval_tracing.set_input(span, text)

            started = time.perf_counter()
            try:
                async with httpx.AsyncClient(timeout=60) as client:
                    resp = await client.post(
                        url, headers=await self._headers(), json={"input": text}
                    )
                    resp.raise_for_status()
                    data = resp.json()
            except Exception:
                record_llm_usage("embed", s.embedding_deployment, None, _elapsed_ms(started), False)
                raise

            usage = data.get("usage", {})
            record_llm_usage("embed", s.embedding_deployment, usage, _elapsed_ms(started), True)
            if usage:
                span.set_attribute("llm.tokens.total", usage.get("total_tokens", 0))

        return data["data"][0]["embedding"]
