"""Phoenix access for the runner: the agents' spans and annotations.

Spans come back as Phoenix's v1 span dicts; attr() reads an attribute from
them whether Phoenix returns the attributes flat ("input.value") or nested.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

import httpx

from .redaction import redact_text

# Our annotations (one per span and name, upserted on reruns).
IDENTIFIER = "stss-eval"


def attr(span: dict[str, Any], key: str, default: Any = None) -> Any:
    attributes = span.get("attributes") or {}
    if key in attributes:
        return attributes[key]
    value: Any = attributes
    for part in key.split("."):
        if not isinstance(value, dict) or part not in value:
            return default
        value = value[part]
    return value


def json_attr(span: dict[str, Any], key: str) -> Any:
    """An attribute holding JSON (output.value of routing, tools), parsed."""
    value = attr(span, key)
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def kind(span: dict[str, Any]) -> str:
    """The OpenInference kind: Phoenix returns it as span_kind, not as an attribute."""
    return str(span.get("span_kind") or attr(span, "openinference.span.kind") or "")


def trace_id(span: dict[str, Any]) -> str:
    return str((span.get("context") or {}).get("trace_id", ""))


def span_id(span: dict[str, Any]) -> str:
    return str((span.get("context") or {}).get("span_id", ""))


class Phoenix:
    def __init__(self, url: str, api_key: str, project: str, client: Any = None) -> None:
        self.url = url.rstrip("/")
        self.project = project
        self._api_key = api_key
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            from phoenix.client import Client

            self._client = Client(base_url=self.url, api_key=self._api_key)
        return self._client

    def trace_url(self, trace: str) -> str:
        return f"{self.url}/redirects/traces/{trace}"

    # --- Spans -------------------------------------------------------------------

    def root_spans(self, since: datetime, limit: int) -> list[dict[str, Any]]:
        """The turns' root agent spans (stss_shared.eval_tracing marks them) since `since`."""
        return list(
            self.client.spans.get_spans(
                project_identifier=self.project,
                start_time=since,
                span_kind="AGENT",
                attributes={"stss.eval.root": True},
                limit=limit,
            )
        )

    def trace_spans(self, trace_ids: Sequence[str]) -> list[dict[str, Any]]:
        if not trace_ids:
            return []
        return list(
            self.client.spans.get_spans(
                project_identifier=self.project, trace_ids=list(trace_ids), limit=1000
            )
        )

    def turn_spans(
        self, turn_id: str, wait_s: float = 45, poll_s: float = 3
    ) -> list[dict[str, Any]]:
        """A turn's spans, once its root has arrived (spans are exported in batches)."""
        deadline = time.monotonic() + wait_s
        while True:
            spans = list(
                self.client.spans.get_spans(
                    project_identifier=self.project, attributes={"turn.id": turn_id}, limit=500
                )
            )
            if any(attr(s, "stss.eval.root") for s in spans) or time.monotonic() > deadline:
                return spans
            time.sleep(poll_s)

    # --- Annotations -------------------------------------------------------------

    def trace_annotations(self, trace_ids: Iterable[str], name: str) -> list[dict[str, Any]]:
        """Trace annotations named `name` of these traces (REST: the client has no call)."""
        ids = list(trace_ids)
        found: list[dict[str, Any]] = []
        headers = {"Authorization": f"Bearer {self._api_key}"}
        with httpx.Client(base_url=self.url, headers=headers, timeout=30) as http:
            for i in range(0, len(ids), 100):
                params: dict[str, Any] = {
                    "trace_ids": ids[i : i + 100],
                    "include_annotation_names": [name],
                    "limit": 1000,
                }
                while True:
                    resp = http.get(f"/v1/projects/{self.project}/trace_annotations", params=params)
                    resp.raise_for_status()
                    body = resp.json()
                    found.extend(body.get("data", []))
                    if not body.get("next_cursor"):
                        break
                    params["cursor"] = body["next_cursor"]
        return found

    def annotated_span_ids(self, span_ids: Sequence[str], name: str) -> set[str]:
        if not span_ids:
            return set()
        annotations = self.client.spans.get_span_annotations(
            span_ids=list(span_ids),
            project_identifier=self.project,
            include_annotation_names=[name],
        )
        return {str(a.get("span_id")) for a in annotations if a.get("identifier") == IDENTIFIER}

    def annotate_span(self, span: str, name: str, result: dict[str, Any]) -> None:
        """Upsert our LLM annotation `name` on a span (explanation redacted)."""
        self.client.spans.add_span_annotation(
            span_id=span,
            annotation_name=name,
            annotator_kind="LLM",
            label=result.get("label"),
            score=result.get("score"),
            explanation=redact_text(str(result.get("explanation") or "")) or None,
            identifier=IDENTIFIER,
            sync=True,
        )
