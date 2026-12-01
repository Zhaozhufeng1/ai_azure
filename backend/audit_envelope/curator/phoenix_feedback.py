"""Rated turns: copy each rating to the eval platform (Arize Phoenix).

The step after feedback_traces.py in a curator run (curator.py). Each change
of a rating marks its row phoenix_status "pending" (stss_shared/feedback_store).
Once the turn's envelope is attached (trace_status "complete", trace_id set),
this step, on every run:

  1. lists the ratings waiting for Phoenix;
  2. upserts the turn's trace annotation "user_feedback" in Phoenix: label
     up | down | none (cleared), score 1 | 0 | none, annotator HUMAN, one per
     user (identifier: a hash of the user's object ID, never the ID itself);
  3. marks the row "synced" (phoenix_at, phoenix_trace_url: the trace in the
     Phoenix UI), or "missing" when Phoenix still has no such trace a day
     after the turn (agents not exporting yet, or an older turn).

Nothing here is deleted: a cleared rating becomes label "none", and Phoenix
keeps every trace and annotation (no retention policy).

Settings (environment; the step is skipped without PHOENIX_URL, or while the
key is still Terraform's placeholder):
    PHOENIX_URL         Phoenix base URL for the API (its internal ingress)
    PHOENIX_PUBLIC_URL  what people open (Front Door), for phoenix_trace_url;
                        PHOENIX_URL when unset
    PHOENIX_API_KEY     a Phoenix system API key (make phoenix-ingest-key)
    and the feedback table and container of feedback_traces.py
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from feedback_traces import COMPLETE, MISSING, PENDING, TRACE_WAIT

logger = logging.getLogger("stss.turn_curator.phoenix")

SYNCED = "synced"
ANNOTATION = "user_feedback"
API_KEY_PLACEHOLDER = "not-set"  # stss_shared.eval_tracing.API_KEY_PLACEHOLDER
SCORES = {"up": 1.0, "down": 0.0}


class TraceNotFound(Exception):
    """Phoenix has no trace with that ID (yet)."""


def user_identifier(oid: str) -> str:
    """One annotation per user, without the user's object ID."""
    return "user:" + hashlib.sha256(oid.encode()).hexdigest()[:16]


def link_base(phoenix_url: str) -> str:
    """Where people open Phoenix (PHOENIX_PUBLIC_URL, Front Door), else the API's URL."""
    return os.environ.get("PHOENIX_PUBLIC_URL", "").strip() or phoenix_url


def trace_url(phoenix_url: str, trace_id: str) -> str:
    """The trace in the Phoenix UI (it resolves the project itself)."""
    return f"{phoenix_url.rstrip('/')}/redirects/traces/{trace_id}"


def annotation(row: dict[str, Any], trace_id: str) -> dict[str, Any]:
    rating = str(row.get("rating") or "none")
    return {
        "trace_id": trace_id,
        "name": ANNOTATION,
        "annotator_kind": "HUMAN",
        "identifier": user_identifier(str(row.get("caller_oid", ""))),
        "result": {"label": rating, "score": SCORES.get(rating)},
        "metadata": {
            "source": "chatbot",
            "turn_id": str(row.get("turn_id", "")),
            "conversation_id": str(row.get("conversation_id", "")),
            "rated_at": row.get("rated_at"),
            "answer_sensitivity": str(row.get("answer_sensitivity", "")),
        },
    }


def run(
    rows: list[dict[str, Any]],
    annotate: Callable[[dict[str, Any]], None],
    update_row: Callable[[dict[str, Any]], None],
    read_trace_id: Callable[[str], str],
    phoenix_url: str,
    now: datetime,
) -> dict[str, int]:
    """Copy the ratings of `rows` to Phoenix. Returns counts by outcome."""
    counts = {SYNCED: 0, MISSING: 0, PENDING: 0, "failed": 0}
    for row in rows:
        if row.get("trace_status") != COMPLETE:
            counts[PENDING] += 1
            continue
        trace_id = str(row.get("trace_id") or "")
        if not trace_id and row.get("trace_blob"):
            # Rows whose envelope was attached before trace_id was kept.
            trace_id = read_trace_id(str(row["trace_blob"]))
        update: dict[str, Any] = {"PartitionKey": row["PartitionKey"], "RowKey": row["RowKey"]}
        try:
            if not trace_id:
                raise TraceNotFound("no trace ID")
            annotate(annotation(row, trace_id))
        except TraceNotFound:
            accepted = datetime.fromtimestamp(float(row.get("accepted_at", 0.0)), UTC)
            if now - accepted <= TRACE_WAIT:
                counts[PENDING] += 1
                continue
            update.update(phoenix_status=MISSING, phoenix_at=now.timestamp())
            counts[MISSING] += 1
        except Exception:  # noqa: BLE001
            # Tried again next run; the other ratings still go.
            logger.exception("Rating of turn %s not copied to Phoenix", row.get("turn_id"))
            counts["failed"] += 1
            continue
        else:
            update.update(
                phoenix_status=SYNCED,
                phoenix_at=now.timestamp(),
                trace_id=trace_id,
                phoenix_trace_url=trace_url(phoenix_url, trace_id),
            )
            counts[SYNCED] += 1
        update_row(update)
    return counts


def _annotator(phoenix_url: str, api_key: str) -> Callable[[dict[str, Any]], None]:
    endpoint = f"{phoenix_url.rstrip('/')}/v1/trace_annotations?sync=true"

    def annotate(data: dict[str, Any]) -> None:
        request = urllib.request.Request(
            endpoint,
            data=json.dumps({"data": [data]}).encode(),
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                response.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise TraceNotFound(data["trace_id"]) from exc
            raise

    return annotate


def run_from_environment(now: datetime) -> dict[str, int] | None:
    """run() against the feedback table and Phoenix; None when not configured."""
    phoenix_url = os.environ.get("PHOENIX_URL", "").strip()
    api_key = os.environ.get("PHOENIX_API_KEY", "").strip()
    endpoint = os.environ.get("FEEDBACK_TABLE_ENDPOINT", "")
    if not phoenix_url or not api_key or api_key == API_KEY_PLACEHOLDER or not endpoint:
        return None
    from azure.data.tables import TableClient, UpdateMode
    from azure.identity import DefaultAzureCredential
    from azure.storage.blob import ContainerClient

    credential = DefaultAzureCredential()
    table = TableClient(
        endpoint, os.environ.get("FEEDBACK_TABLE", "feedback"), credential=credential
    )
    container = ContainerClient(
        os.environ["FEEDBACK_BLOB_ENDPOINT"],
        os.environ.get("FEEDBACK_CONTAINER", "feedback"),
        credential=credential,
    )
    rows = [
        dict(e)
        for e in table.query_entities(
            f"phoenix_status eq '{PENDING}' and trace_status eq '{COMPLETE}'"
        )
    ]

    def read_trace_id(blob: str) -> str:
        try:
            document = json.loads(container.download_blob(blob).readall())
        except Exception:  # noqa: BLE001
            return ""
        return str(document.get("TraceId") or "")

    def update_row(update: dict[str, Any]) -> None:
        table.update_entity(update, mode=UpdateMode.MERGE)

    return run(
        rows,
        _annotator(phoenix_url, api_key),
        update_row,
        read_trace_id,
        link_base(phoenix_url),
        now,
    )
