"""Tests for OpenTelemetry setup (Phase 2.9).

Tests setup_telemetry(), get_tracer(), and add_span_attributes().
Uses a mocked Azure Monitor exporter to avoid actual network calls.

NOTE: conftest.py sets OTEL_SDK_DISABLED=true globally to prevent
instrumentation deadlocks. These tests need the real telemetry path,
so they temporarily unset that variable.
"""

from __future__ import annotations

import logging
import os
from unittest.mock import patch

import pytest
from stss_shared.telemetry import add_span_attributes, get_tracer, setup_telemetry
from opentelemetry import trace


# Helper to temporarily allow real telemetry setup
@pytest.fixture(autouse=True)
def _enable_telemetry() -> None:
    """Temporarily unset OTEL_SDK_DISABLED so setup_telemetry runs fully."""
    old = os.environ.pop("OTEL_SDK_DISABLED", None)
    yield
    if old is not None:
        os.environ["OTEL_SDK_DISABLED"] = old


class TestSetupTelemetry:
    """setup_telemetry() should configure OpenTelemetry correctly."""

    def test_sets_tracer_provider(self) -> None:
        """After setup, a tracer provider should be registered."""
        with (
            patch("stss_shared.telemetry.FastAPIInstrumentor") as mock_fastapi,
            patch("stss_shared.telemetry.HTTPXClientInstrumentor") as mock_httpx,
        ):
            setup_telemetry(service_name="test-service")

        provider = trace.get_tracer_provider()
        assert provider is not None

        # Verify instrumentors were called
        mock_fastapi.return_value.instrument.assert_called_once()
        mock_httpx.return_value.instrument.assert_called_once()

    def test_sets_service_name_in_resource(self) -> None:
        """Service name should be set in the resource attributes."""
        # Reset tracer provider to avoid test order dependency
        import opentelemetry.trace as ot

        ot._TRACER_PROVIDER = None
        ot._TRACER_PROVIDER_SET_ONCE._done = False

        with (
            patch("stss_shared.telemetry.FastAPIInstrumentor"),
            patch("stss_shared.telemetry.HTTPXClientInstrumentor"),
            patch("stss_shared.telemetry.AzureMonitorTraceExporter"),
            patch("stss_shared.telemetry.BatchSpanProcessor"),
        ):
            setup_telemetry(service_name="supervisor", agent_type="supervisor")

        provider = trace.get_tracer_provider()
        resource = provider.resource
        assert resource.attributes["service.name"] == "supervisor"
        assert resource.attributes["service.namespace"] == "stss-pilot"
        assert resource.attributes["agent.type"] == "supervisor"

    def test_with_connection_string(self) -> None:
        """With a connection string, all three signals go to Azure Monitor, signed in."""
        cs = "InstrumentationKey=abc-123;IngestionEndpoint=https://example.com/"
        cred = object()
        with (
            patch("stss_shared.telemetry.FastAPIInstrumentor"),
            patch("stss_shared.telemetry.HTTPXClientInstrumentor"),
            patch("stss_shared.telemetry.AzureMonitorTraceExporter") as trace_exporter,
            patch("stss_shared.telemetry.AzureMonitorLogExporter") as log_exporter,
            patch("stss_shared.telemetry.AzureMonitorMetricExporter") as metric_exporter,
            patch("stss_shared.telemetry.BatchSpanProcessor") as span_processor,
            patch("stss_shared.telemetry.BatchLogRecordProcessor"),
            patch("stss_shared.telemetry.PeriodicExportingMetricReader"),
            patch("stss_shared.telemetry.set_logger_provider") as set_logger_provider,
            patch("stss_shared.telemetry.metrics.set_meter_provider") as set_meter_provider,
            patch(
                "stss_shared.telemetry.LoggingHandler",
                side_effect=lambda **_: logging.NullHandler(),
            ),
        ):
            setup_telemetry(service_name="test", app_insights_connection_string=cs, credential=cred)

        # App Insights has local auth disabled: every exporter signs in with Entra.
        trace_exporter.from_connection_string.assert_called_once_with(cs, credential=cred)
        log_exporter.from_connection_string.assert_called_once_with(cs, credential=cred)
        metric_exporter.from_connection_string.assert_called_once_with(cs, credential=cred)
        span_processor.assert_called_once()
        set_logger_provider.assert_called_once()
        set_meter_provider.assert_called_once()

    def test_default_credential(self) -> None:
        """Without a credential, the exporters use DefaultAzureCredential (the managed identity)."""
        cs = "InstrumentationKey=abc-123;IngestionEndpoint=https://example.com/"
        with (
            patch("stss_shared.telemetry.FastAPIInstrumentor"),
            patch("stss_shared.telemetry.HTTPXClientInstrumentor"),
            patch("stss_shared.telemetry.AzureMonitorTraceExporter") as trace_exporter,
            patch("stss_shared.telemetry.AzureMonitorLogExporter"),
            patch("stss_shared.telemetry.AzureMonitorMetricExporter"),
            patch("stss_shared.telemetry.BatchSpanProcessor"),
            patch("stss_shared.telemetry.BatchLogRecordProcessor"),
            patch("stss_shared.telemetry.PeriodicExportingMetricReader"),
            patch("stss_shared.telemetry.set_logger_provider"),
            patch("stss_shared.telemetry.metrics.set_meter_provider"),
            patch(
                "stss_shared.telemetry.LoggingHandler",
                side_effect=lambda **_: logging.NullHandler(),
            ),
            patch("azure.identity.DefaultAzureCredential") as default_credential,
        ):
            setup_telemetry(service_name="test", app_insights_connection_string=cs)

        default_credential.assert_called_once_with()
        trace_exporter.from_connection_string.assert_called_once_with(
            cs, credential=default_credential.return_value
        )


class TestGetTracer:
    """get_tracer() should return a tracer instance."""

    def test_returns_tracer(self) -> None:
        tracer = get_tracer("test-service")
        assert tracer is not None
        assert hasattr(tracer, "start_as_current_span")

    def test_returns_same_tracer_after_setup(self) -> None:
        with (
            patch("stss_shared.telemetry.FastAPIInstrumentor"),
            patch("stss_shared.telemetry.HTTPXClientInstrumentor"),
        ):
            setup_telemetry(service_name="my-service")

        tracer = get_tracer()
        assert tracer is not None


class TestAddSpanAttributes:
    """add_span_attributes() should add attributes to the current span."""

    def test_adds_attributes_to_active_span(self) -> None:
        # Reset tracer provider to avoid test order dependency
        import opentelemetry.trace as ot

        ot._TRACER_PROVIDER = None
        ot._TRACER_PROVIDER_SET_ONCE._done = False

        with (
            patch("stss_shared.telemetry.FastAPIInstrumentor"),
            patch("stss_shared.telemetry.HTTPXClientInstrumentor"),
        ):
            setup_telemetry(service_name="test")

        tracer = get_tracer()
        with tracer.start_as_current_span("test-span") as span:
            add_span_attributes({"key1": "value1", "key2": 42})

            assert span.attributes.get("key1") == "value1"
            assert span.attributes.get("key2") == 42

    def test_no_error_when_no_active_span(self) -> None:
        """Calling add_span_attributes outside a span should not crash."""
        add_span_attributes({"key": "value"})  # Should not raise
