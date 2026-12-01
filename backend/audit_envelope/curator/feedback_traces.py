"""Rated turns: copy each one's audit envelope into the rating's record.

The last step of a curator run (curator.py). A rating is kept by the
supervisor (stss_shared/feedback_store.py) as a row in the feedback table with
trace_status "pending", and a record blob <oid>/<turn>.record.json. The
turn's envelope exists only once the curator has stored it (15 minutes or
more after the turn), so this step, on every run:

  1. lists the pending ratings;
  2. reads their envelopes from StssTurnEnvelope_CL by turn ID and user (a
     turn ID is chosen by the client, so it is unique only with the user);
  3. writes each one found to <oid>/<turn>.trace.json in the feedback
     container and marks the row "complete" (trace_blob, trace_at, and
     trace_id: the eval platform's annotation step, phoenix_feedback.py,
     finds the turn's trace by it);
  4. marks the row "missing" when the turn ended more than TRACE_WAIT ago and
     still has no envelope (a crashed turn, or one older than the envelope's
     retention).

The envelope is copied as stored: its list columns may be trimmed to the
column size limit, as its TruncatedColumns says.

Settings (environment; the step is skipped without FEEDBACK_TABLE_ENDPOINT):
    FEEDBACK_TABLE_ENDPOINT  the state account's table endpoint
    FEEDBACK_BLOB_ENDPOINT   the state account's blob endpoint
    FEEDBACK_TABLE           default feedback
    FEEDBACK_CONTAINER       default feedback
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger("stss.turn_curator.feedback")

PENDING = "pending"
COMPLETE = "complete"
MISSING = "missing"
TRACE_WAIT = timedelta(days=1)
TABLE = "StssTurnEnvelope_CL"
BATCH = 200  # turn IDs per envelope query

# Same rule as stss_shared.turn_context.valid_id and the APIM policy.
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
# Workspace columns that are not part of the envelope.
_WORKSPACE_COLUMNS = {
    "TenantId",
    "Type",
    "_ResourceId",
    "SourceSystem",
    "MG",
    "ManagementGroupName",
}


def trace_blob_name(oid: str, turn_id: str) -> str:
    return f"{oid}/{turn_id}.trace.json"


def build_query(turn_ids: list[str]) -> str:
    """The latest stored envelope of each turn, per user."""
    ids = json.dumps(sorted(set(turn_ids)))
    return (
        f"{TABLE}\n"
        f"| where TurnId in (dynamic({ids}))\n"
        f"| summarize arg_max(CuratedAt, *) by TurnId, CallerOid"
    )


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, str) and value[:1] in "[{":
        # Dynamic columns can come back as JSON text.
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def trace_document(envelope: dict[str, Any]) -> dict[str, Any]:
    return {k: _jsonable(v) for k, v in envelope.items() if k not in _WORKSPACE_COLUMNS}


def decide(
    row: dict[str, Any], envelopes: dict[tuple[str, str], dict[str, Any]], now: datetime
) -> tuple[str, dict[str, Any] | None]:
    """The row's new trace status, and the envelope to copy if there is one."""
    envelope = envelopes.get((str(row.get("turn_id", "")), str(row.get("caller_oid", ""))))
    if envelope is not None:
        return COMPLETE, envelope
    accepted = datetime.fromtimestamp(float(row.get("accepted_at", 0.0)), UTC)
    if now - accepted > TRACE_WAIT:
        return MISSING, None
    return PENDING, None


def run(
    rows: list[dict[str, Any]],
    query: Callable[[str, datetime], list[dict[str, Any]]],
    write_trace: Callable[[str, bytes], None],
    update_row: Callable[[dict[str, Any]], None],
    now: datetime,
) -> dict[str, int]:
    """Attach the envelopes of `rows` (pending ratings). Returns counts by status."""
    rows = [r for r in rows if _ID.match(str(r.get("turn_id", "")))]
    counts = {COMPLETE: 0, MISSING: 0, PENDING: 0}
    for i in range(0, len(rows), BATCH):
        batch = rows[i : i + BATCH]
        earliest = min(datetime.fromtimestamp(float(r.get("accepted_at", 0.0)), UTC) for r in batch)
        envelopes = {
            (str(e.get("TurnId", "")), str(e.get("CallerOid", ""))): e
            for e in query(build_query([str(r["turn_id"]) for r in batch]), earliest)
        }
        for row in batch:
            status, envelope = decide(row, envelopes, now)
            counts[status] += 1
            if status == PENDING:
                continue
            update: dict[str, Any] = {
                "PartitionKey": row["PartitionKey"],
                "RowKey": row["RowKey"],
                "trace_status": status,
                "trace_at": now.timestamp(),
            }
            if envelope is not None:
                name = trace_blob_name(str(row["caller_oid"]), str(row["turn_id"]))
                write_trace(name, json.dumps(trace_document(envelope), default=str).encode())
                update["trace_blob"] = name
                # The turn's trace in the eval platform (phoenix_feedback.py).
                if envelope.get("TraceId"):
                    update["trace_id"] = str(envelope["TraceId"])
            update_row(update)
    return counts


def run_from_environment(
    query: Callable[[str, datetime], list[dict[str, Any]]], now: datetime
) -> dict[str, int] | None:
    """run() against the feedback table and container; None when not configured."""
    endpoint = os.environ.get("FEEDBACK_TABLE_ENDPOINT", "")
    if not endpoint:
        return None
    from azure.data.tables import TableClient, UpdateMode
    from azure.identity import DefaultAzureCredential
    from azure.storage.blob import ContainerClient, ContentSettings

    credential = DefaultAzureCredential()
    table = TableClient(
        endpoint, os.environ.get("FEEDBACK_TABLE", "feedback"), credential=credential
    )
    container = ContainerClient(
        os.environ["FEEDBACK_BLOB_ENDPOINT"],
        os.environ.get("FEEDBACK_CONTAINER", "feedback"),
        credential=credential,
    )
    rows = [dict(e) for e in table.query_entities(f"trace_status eq '{PENDING}'")]

    def write_trace(name: str, content: bytes) -> None:
        container.upload_blob(
            name,
            content,
            overwrite=True,
            content_settings=ContentSettings(content_type="application/json"),
        )

    def update_row(update: dict[str, Any]) -> None:
        table.update_entity(update, mode=UpdateMode.MERGE)

    return run(rows, query, write_trace, update_row, now)
