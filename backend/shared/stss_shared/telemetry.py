"""OpenTelemetry setup and observability helpers for agent and MCP applications.

Exports all three signals to Application Insights (workspace-based, so they
also land in Log Analytics, where Azure Monitor alerts and Sentinel read them).
App Insights accepts Entra-authenticated telemetry only (local auth disabled):
the exporters sign in with DefaultAzureCredential (the app's managed identity,
AZURE_CLIENT_ID, which holds Monitoring Metrics Publisher on App Insights; your
`az login` locally). The connection string only says where to send.

  - Traces  -> AppRequests / AppDependencies (FastAPI + HTTPX instrumentation,
               custom spans).
  - Logs    -> AppTraces, correlated with the active trace. Structured fields
               passed via `extra=` become AppTraces.Properties.
  - Metrics -> AppMetrics (LLM tokens, task outcomes, security events, ...).

Helpers:
  - record_llm_usage / record_task / record_fanout: metrics.
  - security_event: a structured security log (AppTraces, event_category
    "security") plus a counter. Sentinel analytics rules query these.
  - client_ip_of: caller IP for events (first X-Forwarded-For hop).

Spans and logs inside a conversation turn also carry its turn and conversation
IDs (stss_shared.turn_context), for the Unified Audit Envelope.

The agent workflow spans (marked with stss_shared.eval_tracing) also go,
redacted, to Phoenix for evals when PHOENIX_COLLECTOR_ENDPOINT and
PHOENIX_API_KEY are set; App Insights gets them without their content.

Text such as prompts and answers must go through stss_shared.redaction.redact()
before being logged.

Usage in an agent app:
    from stss_shared.telemetry import setup_telemetry, get_tracer
    tracer = get_tracer("supervisor")
    with tracer.start_as_current_span("llm_call") as span:
        span.set_attribute("model", "gpt-4o")
        ...
"""

from __future__ import annotations

import logging
import os
from typing import Any

from azure.monitor.opentelemetry.exporter import (
    AzureMonitorLogExporter,
    AzureMonitorMetricExporter,
    AzureMonitorTraceExporter,
)
from opentelemetry import metrics, trace
from opentelemetry._logs import set_logger_provider
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from . import eval_tracing
from .turn_context import TurnLogFilter, TurnSpanProcessor

_tracer: trace.Tracer | None = None
_service_name = "stss-pilot"
_instruments: dict[str, Any] = {}

security_logger = logging.getLogger("stss.security")

# Loggers whose records must not be exported: the exporters' own logs would
# feed back into themselves, and the Azure SDKs are noisy.
_NOT_EXPORTED = (
    "azure.monitor.opentelemetry",
    "opentelemetry",
    "azure.core",
    "azure.identity",
    "urllib3",
)

# Console lines (ContainerAppConsoleLogs_CL) carry the turn and trace IDs, so
# container logs join the turn's audit envelope (backend/audit_envelope/).
_CONSOLE_FORMAT = "%(levelname)s %(name)s [turn=%(turn_id)s trace=%(trace_id)s]: %(message)s"
_CONSOLE_DEFAULTS = {"turn_id": "-", "trace_id": "-"}


def _configure_logging() -> None:
    """Send app logs (INFO and up) to the console, which Container Apps collects.

    Without this, Python prints only WARNING and up, so progress logs such as
    "received task" never appear.
    """
    logging.basicConfig(level=logging.INFO)
    for handler in logging.getLogger().handlers:
        if type(handler) is logging.StreamHandler:
            handler.addFilter(TurnLogFilter())
            handler.setFormatter(logging.Formatter(_CONSOLE_FORMAT, defaults=_CONSOLE_DEFAULTS))
    # The Azure SDKs log every HTTP request and AMQP frame at INFO, and httpx
    # every outgoing call; those calls are already traced as AppDependencies.
    logging.getLogger("azure").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _exportable(record: logging.LogRecord) -> bool:
    return not record.name.startswith(_NOT_EXPORTED)


def setup_telemetry(
    service_name: str,
    app_insights_connection_string: str | None = None,
    agent_type: str | None = None,
    credential: Any = None,
) -> None:
    """Initialize OpenTelemetry traces, logs and metrics with export to Application Insights.

    Respects the OTEL_SDK_DISABLED environment variable: if set to "true",
    instrumentation is skipped (useful for tests).

    Args:
        service_name: Name of the service (e.g. "supervisor", "mcp-server").
            Application Insights shows it as AppRoleName "stss-pilot.<service_name>".
        app_insights_connection_string: Optional App Insights connection string.
            If not set, telemetry is still collected but not exported (useful for local dev).
        agent_type: Optional agent type for ABAC context (e.g. "supervisor", "research").
        credential: Entra credential the exporters sign in with; default
            DefaultAzureCredential (the managed identity in Azure).
    """
    global _tracer, _service_name
    _service_name = service_name or _service_name

    # Skip instrumentation when OTEL_SDK_DISABLED=true (e.g., during tests).
    # This prevents FastAPIInstrumentor and HTTPXClientInstrumentor from causing
    # deadlocks when multiple agent apps are imported in the same test run.
    if os.environ.get("OTEL_SDK_DISABLED", "").lower() == "true":
        _tracer = trace.get_tracer(service_name or "stss-pilot")
        return

    _configure_logging()

    # Build resource attributes
    attrs: dict[str, Any] = {
        "service.name": service_name,
        "service.namespace": "stss-pilot",
    }
    if agent_type:
        attrs["agent.type"] = agent_type

    resource = Resource.create(attrs)
    provider = TracerProvider(resource=resource)
    # Stamps turn.id / conversation.id (from baggage) on every span.
    provider.add_span_processor(TurnSpanProcessor())

    # The agent workflow, redacted, to Phoenix (the eval platform) when
    # configured. Spans only: Phoenix never receives logs or metrics.
    phoenix = eval_tracing.phoenix_span_processor()
    if phoenix is not None:
        provider.add_span_processor(phoenix)

    # Export to Application Insights. Its ingestion endpoint does not accept
    # OTLP, so use the Azure Monitor exporters: the connection string gives the
    # endpoint, the credential the Entra token (local auth is disabled, so
    # telemetry without a token is rejected). Without the eval content
    # attributes (prompts, messages, tool data): those are for Phoenix only.
    if app_insights_connection_string:
        cs = app_insights_connection_string
        if credential is None:
            # The process-wide credential (azure_auth): one token cache.
            from .azure_auth import credential as shared_credential

            credential = shared_credential()
        provider.add_span_processor(
            BatchSpanProcessor(
                eval_tracing.without_content(
                    AzureMonitorTraceExporter.from_connection_string(cs, credential=credential)
                )
            )
        )

        # Logs -> AppTraces, with the active trace/span IDs for correlation.
        logger_provider = LoggerProvider(resource=resource)
        logger_provider.add_log_record_processor(
            BatchLogRecordProcessor(
                AzureMonitorLogExporter.from_connection_string(cs, credential=credential)
            )
        )
        set_logger_provider(logger_provider)
        handler = LoggingHandler(level=logging.INFO, logger_provider=logger_provider)
        handler.addFilter(_exportable)
        handler.addFilter(TurnLogFilter())
        logging.getLogger().addHandler(handler)

        # Metrics -> AppMetrics, exported every minute.
        reader = PeriodicExportingMetricReader(
            AzureMonitorMetricExporter.from_connection_string(cs, credential=credential),
            export_interval_millis=60_000,
        )
        metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))

    # Set the global tracer provider
    trace.set_tracer_provider(provider)
    _tracer = trace.get_tracer(service_name)

    # Instrument FastAPI and HTTPX
    FastAPIInstrumentor().instrument()
    HTTPXClientInstrumentor().instrument()


def get_tracer(service_name: str | None = None) -> trace.Tracer:
    """Get a tracer instance for creating custom spans."""
    global _tracer
    if _tracer is None:
        _tracer = trace.get_tracer(service_name or "stss-pilot")
    return _tracer


def add_span_attributes(attributes: dict[str, Any]) -> None:
    """Add attributes to the current span (if any)."""
    span = trace.get_current_span()
    if span.is_recording():
        span.set_attributes(attributes)


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
# Names are what AppMetrics.Name shows and what the Terraform queries, alerts
# and workbook in infra/modules/monitoring use: keep them in sync.

METRIC_LLM_TOKENS = "llm.tokens.total"
METRIC_LLM_PROMPT_TOKENS = "llm.tokens.prompt"
METRIC_LLM_COMPLETION_TOKENS = "llm.tokens.completion"
METRIC_LLM_DURATION = "llm.request.duration"
METRIC_TASKS = "agent.tasks"
METRIC_TASK_DURATION = "agent.task.duration"
METRIC_FANOUT = "agent.fanout.results"
METRIC_SECURITY_EVENTS = "security.events"


def _instrument(kind: str, name: str, unit: str, description: str) -> Any:
    """Create (once) and return a counter or histogram on the global meter."""
    if name not in _instruments:
        meter = metrics.get_meter("stss-pilot")
        create = meter.create_counter if kind == "counter" else meter.create_histogram
        _instruments[name] = create(name, unit=unit, description=description)
    return _instruments[name]


def record_llm_usage(
    operation: str,
    deployment: str,
    usage: dict[str, Any] | None,
    duration_ms: float,
    success: bool,
) -> None:
    """Record token usage and latency of one Azure OpenAI call."""
    attrs = {
        "agent": _service_name,
        "operation": operation,
        "deployment": deployment,
        "success": str(success).lower(),
    }
    _instrument("histogram", METRIC_LLM_DURATION, "ms", "Azure OpenAI call duration").record(
        duration_ms, attrs
    )
    if not usage:
        return
    token_attrs = {k: v for k, v in attrs.items() if k != "success"}
    for name, key, description in (
        (METRIC_LLM_TOKENS, "total_tokens", "LLM tokens used"),
        (METRIC_LLM_PROMPT_TOKENS, "prompt_tokens", "LLM prompt tokens"),
        (METRIC_LLM_COMPLETION_TOKENS, "completion_tokens", "LLM completion tokens"),
    ):
        value = usage.get(key)
        if value:
            _instrument("counter", name, "{token}", description).add(int(value), token_attrs)


def record_task(outcome: str, duration_ms: float, subscription: str) -> None:
    """Record one specialist task: outcome is success|error|unauthorized|expired|crashed."""
    attrs = {"agent": _service_name, "subscription": subscription, "outcome": outcome}
    _instrument("counter", METRIC_TASKS, "{task}", "Specialist tasks processed").add(1, attrs)
    _instrument("histogram", METRIC_TASK_DURATION, "ms", "Specialist task duration").record(
        duration_ms, attrs
    )


def record_fanout(target: str, outcome: str) -> None:
    """Record the supervisor's result for one specialist: success|error|timeout."""
    _instrument("counter", METRIC_FANOUT, "{result}", "Specialist results at the supervisor").add(
        1, {"agent": _service_name, "target": target, "outcome": outcome}
    )


# ---------------------------------------------------------------------------
# Security events
# ---------------------------------------------------------------------------
# event_type values (Sentinel rules match on them):
#   token_rejected       bearer token missing/invalid on an A2A or MCP endpoint
#   gateway_bypass       supervisor called without APIM's gateway token
#   app_token_as_user    app-only token presented where a user token is required
#   delegation_denied    caller not allowed to use a specialist
#   task_token_invalid   sealed task token could not be opened (tampering/replay)
#   task_token_rejected  task token opened but failed verification
#   content_blocked      Content Safety blocked input or censored output
#   rate_limited         caller exceeded the per-user rate limit
#   secret_access_denied caller asked key_vault for a secret its groups may not read


def client_ip_of(request: Any) -> str:
    """Caller IP: the first X-Forwarded-For hop (set by Front Door/APIM), else the peer."""
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if getattr(request, "client", None) else ""


def security_event(
    event_type: str,
    reason: str,
    *,
    caller_oid: str = "",
    client_ip: str = "",
    level: int = logging.WARNING,
    **details: Any,
) -> None:
    """Log a structured security event (AppTraces) and count it (AppMetrics).

    Fields land in AppTraces.Properties: event_category="security", event_type,
    reason, caller_oid, client_ip, agent, plus `details` (stringified). Never
    pass tokens or unredacted user text in `details`.
    """
    fields = {
        "event_category": "security",
        "event_type": event_type,
        "reason": reason,
        "caller_oid": caller_oid,
        "client_ip": client_ip,
        "agent": _service_name,
        **{key: str(value) for key, value in details.items()},
    }
    security_logger.log(
        level,
        "Security event %s: %s (caller %s, ip %s)",
        event_type,
        reason,
        caller_oid or "-",
        client_ip or "-",
        extra=fields,
    )
    _instrument("counter", METRIC_SECURITY_EVENTS, "{event}", "Security events").add(
        1, {"agent": _service_name, "event_type": event_type}
    )
