"""Agent workflow traces for Phoenix (stss_shared.eval_tracing).

Spans are recorded with a private TracerProvider (not the global one) and
exported through PhoenixSpanExporter into an in-memory exporter, so the
tests see exactly what Phoenix would receive.
"""

from __future__ import annotations

import pytest
from stss_shared import eval_tracing
from stss_shared.turn_context import TurnSpanProcessor, bind_turn
from opentelemetry import context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Status, StatusCode

EMAIL = "alice@example.com"
SSN = "123-45-6789"


@pytest.fixture
def recorded(monkeypatch) -> tuple[TracerProvider, InMemorySpanExporter, InMemorySpanExporter]:
    """(provider, what Phoenix receives, what App Insights receives)."""
    # conftest.py disables the SDK (its providers would record nothing).
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    provider = TracerProvider(resource=Resource({"service.name": "test"}))
    provider.add_span_processor(TurnSpanProcessor())
    phoenix = InMemorySpanExporter()
    app_insights = InMemorySpanExporter()
    provider.add_span_processor(
        SimpleSpanProcessor(eval_tracing.PhoenixSpanExporter(phoenix, project="stss-test"))
    )
    provider.add_span_processor(SimpleSpanProcessor(eval_tracing.without_content(app_insights)))
    return provider, phoenix, app_insights


def _by_name(exporter: InMemorySpanExporter) -> dict:
    return {s.name: s for s in exporter.get_finished_spans()}


class TestWhatPhoenixReceives:
    def test_only_marked_spans_of_a_turn(self, recorded) -> None:
        provider, phoenix, app_insights = recorded
        tracer = provider.get_tracer("t")
        with tracer.start_as_current_span("outside.turn") as span:
            eval_tracing.mark(span, eval_tracing.LLM)
        with bind_turn("conv-1", "turn-1"):
            with tracer.start_as_current_span("http.request"):
                pass
            with tracer.start_as_current_span("llm.chat") as span:
                eval_tracing.mark(span, eval_tracing.LLM)

        assert [s.name for s in phoenix.get_finished_spans()] == ["llm.chat"]
        # App Insights still gets every span.
        assert len(app_insights.get_finished_spans()) == 3

    def test_project_on_the_resource(self, recorded) -> None:
        provider, phoenix, _ = recorded
        with bind_turn("", "turn-1"):
            with provider.get_tracer("t").start_as_current_span("s") as span:
                eval_tracing.mark(span, eval_tracing.CHAIN)
        resource = phoenix.get_finished_spans()[0].resource.attributes
        assert resource["openinference.project.name"] == "stss-test"
        assert resource["service.name"] == "test"

    def test_text_redacted_at_the_source(self, recorded) -> None:
        provider, phoenix, _ = recorded
        with bind_turn("conv-1", "turn-1"):
            with provider.get_tracer("t").start_as_current_span("agent") as span:
                eval_tracing.mark(span, eval_tracing.AGENT, name="hr")
                eval_tracing.set_input(span, f"My email is {EMAIL}")
                eval_tracing.set_output(span, {"answer": f"SSN {SSN}"})
        attrs = phoenix.get_finished_spans()[0].attributes
        assert attrs["input.value"] == "My email is [EMAIL]"
        assert attrs["input.mime_type"] == "text/plain"
        assert SSN not in attrs["output.value"] and "[SSN]" in attrs["output.value"]
        assert attrs["output.mime_type"] == "application/json"

    def test_unredacted_attributes_redacted_by_the_exporter(self, recorded) -> None:
        """A span set without the helpers is still redacted before it leaves."""
        provider, phoenix, app_insights = recorded
        with bind_turn("conv-1", "turn-1"):
            with provider.get_tracer("t").start_as_current_span("raw") as span:
                eval_tracing.mark(span, eval_tracing.TOOL)
                span.set_attribute("input.value", f"mail {EMAIL}")
                span.set_attribute("tool.result.note", f"call 555-123-4567 or {EMAIL}")
                span.set_attribute("tags", ["ok", EMAIL])
                span.add_event("exception", {"exception.message": f"bad {EMAIL}"})
                span.set_status(Status(StatusCode.ERROR, f"failed for {EMAIL}"))
        exported = phoenix.get_finished_spans()[0]
        flat = repr(dict(exported.attributes)) + repr(exported.events[0].attributes)
        assert EMAIL not in flat and "555-123-4567" not in flat
        assert exported.attributes["tags"] == ("ok", "[EMAIL]")
        assert EMAIL not in exported.status.description
        # The original span is unchanged for App Insights (minus the content).
        original = app_insights.get_finished_spans()[0]
        assert "input.value" not in original.attributes
        assert EMAIL in original.attributes["tool.result.note"]

    def test_identifiers_kept_verbatim(self, recorded) -> None:
        provider, phoenix, _ = recorded
        digits = "4111111111111111"  # would be masked as a card number in text
        with bind_turn("conv-1", "turn-1"):
            with provider.get_tracer("t").start_as_current_span("s") as span:
                eval_tracing.mark(span, eval_tracing.CHAIN)
                span.set_attribute("task.id", digits)
        assert phoenix.get_finished_spans()[0].attributes["task.id"] == digits

    def test_root_span_is_reparented_and_renamed(self, recorded) -> None:
        provider, phoenix, _ = recorded
        tracer = provider.get_tracer("t")
        with bind_turn("conv-1", "turn-1"):
            with tracer.start_as_current_span("POST /a2a/tasks"):
                with tracer.start_as_current_span("agent_worker.process") as span:
                    span.set_attribute("session.id", "bus-session")
                    span.set_attribute("caller.oid", "oid-1")
                    span.set_attribute("caller.groups", "g1,g2")
                    eval_tracing.mark(span, eval_tracing.AGENT, name="supervisor", root=True)
                    with tracer.start_as_current_span("llm.chat") as child:
                        eval_tracing.mark(child, eval_tracing.LLM)

        spans = _by_name(phoenix)
        assert set(spans) == {"supervisor", "llm.chat"}
        root = spans["supervisor"]
        assert root.parent is None
        assert root.attributes["agent.name"] == "supervisor"
        # Phoenix sessions are conversations; the bus session is kept apart.
        assert root.attributes["session.id"] == "conv-1"
        assert root.attributes["stss.bus_session.id"] == "bus-session"
        assert "caller.oid" not in root.attributes and "caller.groups" not in root.attributes
        assert spans["llm.chat"].parent.span_id == root.context.span_id

    def test_fails_closed_when_redaction_fails(self, recorded, monkeypatch) -> None:
        provider, phoenix, _ = recorded
        exporter = eval_tracing.PhoenixSpanExporter(InMemorySpanExporter())

        def broken(*args, **kwargs):
            raise RuntimeError("redaction broke")

        with bind_turn("conv-1", "turn-1"):
            with provider.get_tracer("t").start_as_current_span("s") as span:
                eval_tracing.mark(span, eval_tracing.CHAIN)
                span.set_attribute("note", "text")
        finished = phoenix.get_finished_spans()[0]
        monkeypatch.setattr(eval_tracing, "redact", broken)
        exporter.export([finished])
        assert exporter.dropped == 1
        assert exporter._inner.get_finished_spans() == ()


class TestMarkingHelpers:
    def test_llm_request_and_response(self, recorded) -> None:
        provider, phoenix, app_insights = recorded
        messages = [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": f"I am {EMAIL}"},
        ]
        with bind_turn("conv-1", "turn-1"):
            with provider.get_tracer("t").start_as_current_span("llm.chat") as span:
                eval_tracing.mark(span, eval_tracing.LLM)
                eval_tracing.set_llm_request(span, "gpt-5-mini", messages, {"temperature": 0})
                eval_tracing.set_llm_response(
                    span, "Hello", {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}
                )
        attrs = phoenix.get_finished_spans()[0].attributes
        assert attrs["llm.model_name"] == "gpt-5-mini"
        assert attrs["llm.input_messages.0.message.role"] == "system"
        assert attrs["llm.input_messages.1.message.content"] == "I am [EMAIL]"
        assert attrs["input.value"] == "I am [EMAIL]"
        assert attrs["llm.output_messages.0.message.content"] == "Hello"
        assert attrs["llm.token_count.total"] == 9
        # App Insights keeps the token counts, not the messages.
        ai_attrs = app_insights.get_finished_spans()[0].attributes
        assert not any(k.startswith("llm.input_messages") for k in ai_attrs)
        assert "output.value" not in ai_attrs
        assert ai_attrs["llm.token_count.total"] == 9

    def test_tool_call(self, recorded) -> None:
        provider, phoenix, _ = recorded
        with bind_turn("conv-1", "turn-1"):
            with provider.get_tracer("t").start_as_current_span("tool.ai_search") as span:
                eval_tracing.mark(span, eval_tracing.TOOL, name="ai_search")
                eval_tracing.set_tool_call(span, "ai_search", {"query": f"leave for {EMAIL}"})
        exported = phoenix.get_finished_spans()[0]
        assert exported.name == "ai_search"
        assert exported.attributes["tool.name"] == "ai_search"
        assert EMAIL not in exported.attributes["tool.parameters"]

    def test_helpers_ignore_non_recording_spans(self) -> None:
        from opentelemetry.trace import INVALID_SPAN

        eval_tracing.mark(INVALID_SPAN, eval_tracing.AGENT, name="x", root=True)
        eval_tracing.set_input(INVALID_SPAN, "x")
        eval_tracing.set_llm_response(INVALID_SPAN, "x", {"total_tokens": 1})

    def test_strip_content_returns_the_span_without_content(self, recorded) -> None:
        provider, _, app_insights = recorded
        with provider.get_tracer("t").start_as_current_span("plain") as span:
            span.set_attribute("llm.tokens.total", 3)
        plain = app_insights.get_finished_spans()[0]
        assert eval_tracing.strip_content(plain) is plain


class TestSettings:
    @pytest.mark.parametrize(
        ("endpoint", "key"),
        [("", "k"), ("https://phoenix", ""), ("https://phoenix", eval_tracing.API_KEY_PLACEHOLDER)],
    )
    def test_off_without_endpoint_or_key(self, monkeypatch, endpoint, key) -> None:
        monkeypatch.setenv("PHOENIX_COLLECTOR_ENDPOINT", endpoint)
        monkeypatch.setenv("PHOENIX_API_KEY", key)
        assert eval_tracing.phoenix_settings() is None
        assert eval_tracing.phoenix_span_processor() is None

    def test_on_with_both(self, monkeypatch) -> None:
        monkeypatch.setenv("PHOENIX_COLLECTOR_ENDPOINT", "https://phoenix.example/")
        monkeypatch.setenv("PHOENIX_API_KEY", "key-1")
        monkeypatch.delenv("PHOENIX_PROJECT_NAME", raising=False)
        assert eval_tracing.phoenix_settings() == (
            "https://phoenix.example",
            "key-1",
            eval_tracing.DEFAULT_PROJECT,
        )
        processor = eval_tracing.phoenix_span_processor()
        assert processor is not None
        processor.shutdown()


def test_no_context_leak() -> None:
    """bind_turn in these tests detaches its context."""
    from stss_shared.turn_context import current_turn

    assert current_turn(context.get_current()) == ("", "")
