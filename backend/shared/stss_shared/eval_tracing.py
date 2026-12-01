"""Agent workflow traces for the eval platform (Arize Phoenix, backend/eval/).

Phoenix receives the agent workflow only: the spans of a conversation turn
that the agents mark with an OpenInference span kind. No HTTP, Service Bus
plumbing, logs or metrics, which stay in Application Insights
(stss_shared.telemetry).

Marking spans (the agents and shared clients do this):

    with tracer.start_as_current_span("specialist_hr.process") as span:
        eval_tracing.mark(span, eval_tracing.CHAIN)
        eval_tracing.set_input(span, prompt)
        ...
        eval_tracing.set_output(span, answer)

  Kinds: AGENT (an agent handling one task), CHAIN (a step of its workflow:
  routing, fan-out, delegation), LLM, EMBEDDING, TOOL. A turn's tree in
  Phoenix starts at the entry agent's inbox task (`root=True`); every
  specialist's task hangs under the supervisor's delegation to it.

Redaction, always, twice:

  1. At the source: set_input / set_output / set_llm_* / set_tool_* pass every
     text through stss_shared.redaction.redact() (up to MAX_TRACE_TEXT_CHARS).
  2. In the exporter: PhoenixSpanExporter redacts every string attribute,
     event attribute and status message again before a span leaves the
     process, so a span someone marked without the helpers is still redacted.
     A span that cannot be redacted is dropped, never sent as is (fail closed).

What the exporter sends: spans with an OpenInference kind and a turn ID
(turn.id, set by turn_context), with
  - the turn's conversation ID as session.id (Phoenix's Sessions view), the
    Service Bus session ID renamed to stss.bus_session.id;
  - caller identities removed (caller.oid, caller.groups);
  - the root span's parent removed (its parent is the HTTP request that queued
    the turn, which Phoenix never receives) and agent spans named after the
    agent (stss.eval.name).

Application Insights gets the same spans without the content attributes
(input/output values, messages, tool parameters): without_content() wraps
its exporter, so the audit trail and its cost do not change.

Settings (environment; Phoenix export is off unless both are set):
    PHOENIX_COLLECTOR_ENDPOINT  Phoenix base URL (spans go to <url>/v1/traces)
    PHOENIX_API_KEY             a Phoenix system API key (make phoenix-ingest-key)
    PHOENIX_PROJECT_NAME        default "stss-agents"
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping, Sequence
from typing import Any

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Span
from opentelemetry.trace.status import Status

from .redaction import redact

logger = logging.getLogger("stss.eval_tracing")

# OpenInference span kinds.
AGENT = "AGENT"
CHAIN = "CHAIN"
LLM = "LLM"
EMBEDDING = "EMBEDDING"
TOOL = "TOOL"

SPAN_KIND = "openinference.span.kind"
INPUT_VALUE = "input.value"
INPUT_MIME = "input.mime_type"
OUTPUT_VALUE = "output.value"
OUTPUT_MIME = "output.mime_type"
SESSION_ID = "session.id"
# Ours: the turn's root span (its parent is dropped on export), the name it
# shows in Phoenix, and the turn's outcome on the root.
EVAL_ROOT = "stss.eval.root"
EVAL_NAME = "stss.eval.name"
OUTCOME = "stss.outcome"

# The same limit as the kept ratings (conversation_store.MAX_TEXT_CHARS).
MAX_TRACE_TEXT_CHARS = 30_000
# The exporter redacts again; the headroom keeps text the source already
# redacted and truncated from being truncated a second time.
_EXPORT_MAX_CHARS = MAX_TRACE_TEXT_CHARS + 200

DEFAULT_PROJECT = "stss-agents"
# Terraform creates the agents' key secret with this value; the operator
# replaces it with a real key (make phoenix-ingest-key). Export stays off until then.
API_KEY_PLACEHOLDER = "not-set"

# Attributes holding prompts, answers, messages or tool data. Application
# Insights never receives them (without_content).
CONTENT_PREFIXES = (
    "input.",
    "output.",
    "llm.input_messages",
    "llm.output_messages",
    "llm.invocation_parameters",
    "tool.parameters",
    "retrieval.documents",
    "embedding.embeddings",
)

# Not sent to Phoenix: who asked (Phoenix needs the workflow, not the user).
_DROPPED = frozenset({"caller.oid", "caller.groups", "claimed_caller_oid"})
# Identifiers and enumerations: kept as they are (redacting them gains
# nothing, and a long all-digit ID could be mistaken for a card number).
_VERBATIM = frozenset(
    {
        SPAN_KIND,
        INPUT_MIME,
        OUTPUT_MIME,
        EVAL_NAME,
        OUTCOME,
        "llm.model_name",
        "llm.provider",
        "llm.system",
        "tool.name",
        "agent.name",
        "openinference.project.name",
    }
)


def _verbatim(key: str) -> bool:
    return key in _VERBATIM or key.endswith(".id") or key.endswith("_id")


# --- Marking spans (source side) -------------------------------------------


def _text(value: Any) -> tuple[str, str]:
    """(redacted text, MIME type) of a value: JSON for anything not a string."""
    if isinstance(value, str):
        return redact(value, max_chars=MAX_TRACE_TEXT_CHARS), "text/plain"
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(value)
    return redact(text, max_chars=MAX_TRACE_TEXT_CHARS), "application/json"


def mark(span: Span, kind: str, *, name: str = "", root: bool = False) -> None:
    """Make `span` part of the agent workflow Phoenix receives.

    `name` replaces the span's name in Phoenix only (App Insights keeps the
    original, which KQL queries match on); `root` starts the turn's tree.
    """
    if not span.is_recording():
        return
    span.set_attribute(SPAN_KIND, kind)
    if name:
        span.set_attribute(EVAL_NAME, name)
        if kind == AGENT:
            span.set_attribute("agent.name", name)
    if root:
        span.set_attribute(EVAL_ROOT, True)


def set_input(span: Span, value: Any) -> None:
    if span.is_recording():
        text, mime = _text(value)
        span.set_attributes({INPUT_VALUE: text, INPUT_MIME: mime})


def set_output(span: Span, value: Any) -> None:
    if span.is_recording():
        text, mime = _text(value)
        span.set_attributes({OUTPUT_VALUE: text, OUTPUT_MIME: mime})


def set_llm_request(
    span: Span, model: str, messages: Sequence[Mapping[str, Any]], parameters: Mapping[str, Any]
) -> None:
    """An LLM span's model, prompt messages and invocation parameters."""
    if not span.is_recording():
        return
    attrs: dict[str, Any] = {
        "llm.model_name": model,
        "llm.provider": "azure",
        "llm.system": "openai",
        "llm.invocation_parameters": _text(dict(parameters))[0],
    }
    for i, message in enumerate(messages):
        attrs[f"llm.input_messages.{i}.message.role"] = str(message.get("role", ""))
        attrs[f"llm.input_messages.{i}.message.content"] = _text(message.get("content", ""))[0]
    span.set_attributes(attrs)
    # Phoenix shows input.value in its tables: the last message (the question).
    if messages:
        set_input(span, messages[-1].get("content", ""))


def set_llm_response(span: Span, content: Any, usage: Mapping[str, Any] | None) -> None:
    """An LLM span's answer and token counts."""
    if not span.is_recording():
        return
    span.set_attributes(
        {
            "llm.output_messages.0.message.role": "assistant",
            "llm.output_messages.0.message.content": _text(content)[0],
        }
    )
    set_output(span, content)
    usage = usage or {}
    for key, name in (
        ("prompt_tokens", "llm.token_count.prompt"),
        ("completion_tokens", "llm.token_count.completion"),
        ("total_tokens", "llm.token_count.total"),
    ):
        if usage.get(key) is not None:
            span.set_attribute(name, int(usage[key]))


def set_tool_call(span: Span, name: str, arguments: Mapping[str, Any]) -> None:
    if span.is_recording():
        span.set_attributes({"tool.name": name, "tool.parameters": _text(dict(arguments))[0]})
        set_input(span, dict(arguments))


# --- Export --------------------------------------------------------------------


def _copy(span: ReadableSpan, **changes: Any) -> ReadableSpan:
    """`span` with some fields replaced (ReadableSpan is immutable)."""
    fields: dict[str, Any] = {
        "name": span.name,
        "context": span.context,
        "parent": span.parent,
        "resource": span.resource,
        "attributes": dict(span.attributes or {}),
        "events": span.events,
        "links": span.links,
        "kind": span.kind,
        "status": span.status,
        "start_time": span.start_time,
        "end_time": span.end_time,
        "instrumentation_scope": span.instrumentation_scope,
    }
    fields.update(changes)
    return ReadableSpan(**fields)


def is_content(key: str) -> bool:
    return key.startswith(CONTENT_PREFIXES)


def strip_content(span: ReadableSpan) -> ReadableSpan:
    """`span` without its content attributes (itself when it has none)."""
    attributes = span.attributes or {}
    if not any(is_content(k) for k in attributes):
        return span
    return _copy(span, attributes={k: v for k, v in attributes.items() if not is_content(k)})


class _ContentFreeExporter(SpanExporter):
    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._inner.export([strip_content(s) for s in spans])

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return self._inner.force_flush(timeout_millis)


def without_content(exporter: SpanExporter) -> SpanExporter:
    """Wrap an exporter (App Insights) so it never receives content attributes."""
    return _ContentFreeExporter(exporter)


def is_workflow_span(span: ReadableSpan) -> bool:
    """A span of a turn's agent workflow (what Phoenix receives)."""
    attributes = span.attributes or {}
    return bool(attributes.get(SPAN_KIND)) and bool(attributes.get("turn.id"))


def _redact_value(key: str, value: Any) -> Any:
    if _verbatim(key):
        return value
    if isinstance(value, str):
        return redact(value, max_chars=_EXPORT_MAX_CHARS)
    if isinstance(value, (list, tuple)) and any(isinstance(v, str) for v in value):
        return tuple(
            redact(v, max_chars=_EXPORT_MAX_CHARS) if isinstance(v, str) else v for v in value
        )
    return value


def _redact_attributes(attributes: Mapping[str, Any]) -> dict[str, Any]:
    return {k: _redact_value(k, v) for k, v in attributes.items() if k not in _DROPPED}


def for_phoenix(span: ReadableSpan, resource: Resource) -> ReadableSpan:
    """The redacted copy of a workflow span that Phoenix receives."""
    attributes = _redact_attributes(span.attributes or {})
    # Phoenix groups traces into sessions by session.id: the conversation.
    bus_session = attributes.pop(SESSION_ID, None)
    if bus_session is not None:
        attributes["stss.bus_session.id"] = bus_session
    if attributes.get("conversation.id"):
        attributes[SESSION_ID] = attributes["conversation.id"]
    events = [
        Event(e.name, _redact_attributes(e.attributes or {}), e.timestamp) for e in span.events
    ]
    status = span.status
    if status.description:
        status = Status(status.status_code, redact(status.description, max_chars=2000))
    return _copy(
        span,
        name=str(attributes.get(EVAL_NAME) or span.name),
        parent=None if attributes.get(EVAL_ROOT) else span.parent,
        resource=resource,
        attributes=attributes,
        events=events,
        status=status,
    )


class PhoenixSpanExporter(SpanExporter):
    """Sends the agent workflow spans, redacted, to Phoenix (see the module doc)."""

    def __init__(self, inner: SpanExporter, project: str = DEFAULT_PROJECT) -> None:
        self._inner = inner
        self._project = project
        self._resources: dict[int, Resource] = {}
        self.dropped = 0

    def _resource(self, resource: Resource) -> Resource:
        # Spans of one process share their resource: merge the project once.
        key = id(resource)
        if key not in self._resources:
            self._resources[key] = resource.merge(
                Resource({"openinference.project.name": self._project})
            )
        return self._resources[key]

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        batch: list[ReadableSpan] = []
        for span in spans:
            if not is_workflow_span(span):
                continue
            try:
                batch.append(for_phoenix(span, self._resource(span.resource)))
            except Exception:  # noqa: BLE001
                # Fail closed: a span that cannot be redacted is never sent.
                self.dropped += 1
                logger.warning("Agent span %s not sent to Phoenix: redaction failed", span.name)
        if not batch:
            return SpanExportResult.SUCCESS
        return self._inner.export(batch)

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return self._inner.force_flush(timeout_millis)


def phoenix_settings() -> tuple[str, str, str] | None:
    """(endpoint, API key, project) from the environment, or None when export is off."""
    endpoint = os.environ.get("PHOENIX_COLLECTOR_ENDPOINT", "").strip().rstrip("/")
    key = os.environ.get("PHOENIX_API_KEY", "").strip()
    if not endpoint or not key or key == API_KEY_PLACEHOLDER:
        return None
    project = os.environ.get("PHOENIX_PROJECT_NAME", "").strip() or DEFAULT_PROJECT
    return endpoint, key, project


def phoenix_span_processor() -> BatchSpanProcessor | None:
    """The span processor that exports to Phoenix, or None when it is not configured."""
    settings = phoenix_settings()
    if settings is None:
        return None
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    endpoint, key, project = settings
    otlp = OTLPSpanExporter(
        endpoint=f"{endpoint}/v1/traces",
        headers={"authorization": f"Bearer {key}"},
        timeout=10,
    )
    logger.info("Agent workflow traces go to Phoenix project %s", project)
    return BatchSpanProcessor(PhoenixSpanExporter(otlp, project))
