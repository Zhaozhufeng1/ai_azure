"""OpenTelemetry setup for agent and MCP applications.

Configures:
  - OTLP exporter to send traces to Application Insights (via the connection string).
  - FastAPI instrumentation for automatic request/response tracing.
  - HTTPX instrumentation for downstream call tracing.
  - Custom span attributes for agent-specific context (agent_type, task_id, etc.).

Usage in an agent app:
    from igm_shared.telemetry import setup_telemetry, get_tracer
    tracer = get_tracer("supervisor")
    with tracer.start_as_current_span("llm_call") as span:
        span.set_attribute("model", "gpt-4o")
        ...
"""

from __future__ import annotations

import os
from typing import Any

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

_tracer: trace.Tracer | None = None


def setup_telemetry(
    service_name: str,
    app_insights_connection_string: str | None = None,
    agent_type: str | None = None,
) -> None:
    """Initialize OpenTelemetry with OTLP export to Application Insights.

    Respects the OTEL_SDK_DISABLED environment variable: if set to "true",
    instrumentation is skipped (useful for tests).

    Args:
        service_name: Name of the service (e.g. "supervisor", "mcp-server").
        app_insights_connection_string: Optional App Insights connection string.
            If not set, traces are still collected but not exported (useful for local dev).
        agent_type: Optional agent type for ABAC context (e.g. "supervisor", "research").
    """
    global _tracer

    # Skip instrumentation when OTEL_SDK_DISABLED=true (e.g., during tests).
    # This prevents FastAPIInstrumentor and HTTPXClientInstrumentor from causing
    # deadlocks when multiple agent apps are imported in the same test run.
    if os.environ.get("OTEL_SDK_DISABLED", "").lower() == "true":
        _tracer = trace.get_tracer(service_name or "igm-pilot")
        return

    # Build resource attributes
    attrs: dict[str, Any] = {
        "service.name": service_name,
        "service.namespace": "igm-pilot",
    }
    if agent_type:
        attrs["agent.type"] = agent_type

    resource = Resource.create(attrs)
    provider = TracerProvider(resource=resource)

    # Configure OTLP exporter if connection string is available
    # Application Insights OTLP endpoint format:
    # https://<instrumentation-key>.in.applicationinsights.azure.com/v2/traces
    if app_insights_connection_string:
        # Parse connection string to extract instrumentation key and ingestion endpoint
        cs_parts = dict(
            part.split("=", 1) for part in app_insights_connection_string.split(";") if "=" in part
        )
        ikey = cs_parts.get("InstrumentationKey", "")
        ingestion_endpoint = cs_parts.get(
            "IngestionEndpoint", "https://in.applicationinsights.azure.com/"
        )
        otlp_endpoint = f"{ingestion_endpoint.rstrip('/')}/v2/traces"

        exporter = OTLPSpanExporter(
            endpoint=otlp_endpoint,
            headers={"x-api-key": ikey} if ikey else {},
        )
        provider.add_span_processor(BatchSpanProcessor(exporter))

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
        _tracer = trace.get_tracer(service_name or "igm-pilot")
    return _tracer


def add_span_attributes(attributes: dict[str, Any]) -> None:
    """Add attributes to the current span (if any)."""
    span = trace.get_current_span()
    if span.is_recording():
        span.set_attributes(attributes)
