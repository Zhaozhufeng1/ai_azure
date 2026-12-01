"""Client for calling Azure AI Foundry (OpenAI) models *through APIM*.

Every LLM call is routed via the APIM gateway so it is authenticated
(Agent app role) and logged centrally.

Includes OpenTelemetry tracing and token/latency metrics (AppMetrics
llm.tokens.* and llm.request.duration) for cost and performance monitoring.

Fallback model: chat() calls the primary deployment (AOAI_CHAT_DEPLOYMENT) and
switches to the approved paired model (AOAI_CHAT_FALLBACK_DEPLOYMENT) when the
primary is unavailable: a model kill, a timeout or connection error, or HTTP
404/408/429/5xx (APIM's 503 for a model kill included). Never on 400/401/403:
a content filter block or a refused token must not be retried on another model.
An agent or global kill stops both. Each attempt is its own llm.chat span; the
fallback span carries llm.fallback = true and llm.fallback.reason.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx
from stss_kill_switch import KillSwitchEngaged, enforce, this_agent

from . import eval_tracing
from .azure_auth import azure_token
from .config import get_settings
from .telemetry import get_tracer, record_llm_usage

logger = logging.getLogger(__name__)

# Statuses that mean "this deployment is unavailable", not "this request is bad".
FALLBACK_STATUSES = frozenset({404, 408, 429, 500, 502, 503, 504})


class ModelUnavailable(Exception):
    """The deployment could not answer; another model may."""

    def __init__(self, deployment: str, reason: str, cause: BaseException) -> None:
        self.deployment = deployment
        self.reason = reason
        self.cause = cause
        super().__init__(f"{deployment} unavailable ({reason})")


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
        primary = s.chat_deployment
        fallback = s.chat_fallback_deployment
        if not fallback or fallback == primary:
            try:
                return await self._chat_on(primary, messages, kwargs, fallback_reason="")
            except ModelUnavailable as exc:
                raise exc.cause from None
        try:
            return await self._chat_on(primary, messages, kwargs, fallback_reason="")
        except KillSwitchEngaged as exc:
            if exc.kill.scope != "model":
                raise  # An agent or global kill stops every model.
            reason = f"kill_switch:{exc.kill.label}"
            cause: BaseException = exc
        except ModelUnavailable as exc:
            reason, cause = exc.reason, exc.cause
        logger.warning("Chat on %s failed (%s); falling back to %s", primary, reason, fallback)
        try:
            return await self._chat_on(fallback, messages, kwargs, fallback_reason=reason)
        except ModelUnavailable as exc:
            raise exc.cause from cause

    async def _chat_on(
        self,
        deployment: str,
        messages: list[dict[str, Any]],
        kwargs: dict[str, Any],
        *,
        fallback_reason: str,
    ) -> str:
        """One chat call on `deployment`. ModelUnavailable when another model may answer."""
        s = self._settings
        url = (
            f"{s.apim_base_url}/openai/deployments/{deployment}"
            f"/chat/completions?api-version={s.aoai_api_version}"
        )
        payload = {"messages": messages, **kwargs}
        # Kill switch: this agent or the model (APIM enforces both as well).
        await enforce("aoai_client", agent=this_agent(), model=deployment)

        with self._tracer.start_as_current_span("llm.chat") as span:
            span.set_attribute("llm.deployment", deployment)
            span.set_attribute("llm.api_version", s.aoai_api_version)
            span.set_attribute("llm.messages.count", len(messages))
            if fallback_reason:
                span.set_attribute("llm.fallback", True)
                span.set_attribute("llm.fallback.reason", fallback_reason)
            # The eval platform's view of the call (redacted; never in App Insights).
            eval_tracing.mark(span, eval_tracing.LLM)
            eval_tracing.set_llm_request(span, deployment, messages, kwargs)

            started = time.perf_counter()
            try:
                async with httpx.AsyncClient(timeout=60) as client:
                    resp = await client.post(url, headers=await self._headers(), json=payload)
                    try:
                        resp.raise_for_status()
                    except Exception as exc:
                        status = getattr(resp, "status_code", None)
                        if status in FALLBACK_STATUSES:
                            raise ModelUnavailable(deployment, f"http_{status}", exc) from exc
                        raise
                    data = resp.json()
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                record_llm_usage("chat", deployment, None, _elapsed_ms(started), False)
                raise ModelUnavailable(deployment, type(exc).__name__, exc) from exc
            except Exception:
                record_llm_usage("chat", deployment, None, _elapsed_ms(started), False)
                raise

            # Record token usage for cost monitoring
            usage = data.get("usage", {})
            record_llm_usage("chat", deployment, usage, _elapsed_ms(started), True)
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
