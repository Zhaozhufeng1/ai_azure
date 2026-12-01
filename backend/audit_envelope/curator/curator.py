"""Turn-envelope curator: stores one Unified Audit Envelope per conversation turn.

Runs as a scheduled Container Apps job (infra/modules/audit_envelope). Each run:

  1. Picks the window [now - lag - catchup, now - lag). The lag lets the
     slowest sources (platform logs and metrics) arrive first.
  2. Runs the workspace function StssTurnEnvelopes(start, end) (from
     infra/modules/audit_envelope/kql/turn_envelopes.kql) for that window, minus the turns
     already in StssTurnEnvelope_CL. So a failed or skipped run is caught up by
     the next one, and a window is never written twice once it is queryable.
  3. Trims list columns that would exceed Log Analytics' column size limit.
  4. Uploads the envelopes through the Logs Ingestion API (data collection
     rule -> custom table StssTurnEnvelope_CL), where Sentinel and the
     StssTurnEnvelope function read them.
  5. Copies the stored envelopes of rated turns into their rating records
     (feedback_traces.py), when FEEDBACK_TABLE_ENDPOINT is set.
  6. Copies the ratings to the eval platform as Phoenix trace annotations
     (phoenix_feedback.py), when PHOENIX_URL and PHOENIX_API_KEY are set.

Backfill (up to 2 days back: older TimeGenerated values are not accepted):
    python curator.py --start 2026-11-01T00:00:00Z --end 2026-11-01T06:00:00Z
Dry run (prints envelopes, uploads nothing):
    python curator.py --dry-run

Settings (environment):
    LOG_ANALYTICS_WORKSPACE_ID  workspace (customer) ID to query
    LOGS_INGESTION_ENDPOINT     data collection endpoint URL
    DCR_IMMUTABLE_ID            data collection rule immutable ID
    DCR_STREAM_NAME             default Custom-StssTurnEnvelope_CL
    ENVELOPE_FUNCTION           default StssTurnEnvelopes
    LAG_MINUTES                 default 15
    CATCHUP_MINUTES             default 120
    AZURE_CLIENT_ID             the job's user-assigned managed identity
    FEEDBACK_TABLE_ENDPOINT, FEEDBACK_BLOB_ENDPOINT, FEEDBACK_TABLE,
    FEEDBACK_CONTAINER          rated turns (step 5): see feedback_traces.py
    PHOENIX_URL, PHOENIX_API_KEY  ratings to Phoenix (step 6): see phoenix_feedback.py
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger("stss.turn_curator")

CURATOR_VERSION = "1.1"
TABLE = "StssTurnEnvelope_CL"

# Log Analytics truncates a column value above 32 KB; stay under it.
MAX_COLUMN_BYTES = 30_000
LIST_COLUMNS = (
    "Agents",
    "ToolCalls",
    "GatewayCalls",
    "Spans",
    "AppLogs",
    "SecurityEvents",
    "Exceptions",
    "ContainerLogs",
    "Replicas",
    "PlatformLogs",
    "PlatformMetrics",
    "EdgeRequests",
)
TEXT_COLUMNS = ("PromptRedacted", "AnswerRedacted")


def curation_window(now: datetime, lag: timedelta, catchup: timedelta) -> tuple[datetime, datetime]:
    """The window of turn end times this run covers."""
    end = now - lag
    return end - catchup, end


def _kql_datetime(value: datetime) -> str:
    return f"datetime({value.astimezone(UTC).isoformat()})"


def build_query(start: datetime, end: datetime, function: str) -> str:
    """Envelopes for turns that ended in [start, end) and are not stored yet."""
    s, e = _kql_datetime(start), _kql_datetime(end)
    return (
        f"{function}({s}, {e})\n"
        f"| join kind=leftanti (\n"
        f"    {TABLE}\n"
        f"    | where TimeGenerated between (({s} - 1h) .. ({e} + 1h))\n"
        f"    | distinct TurnId\n"
        f") on TurnId"
    )


def _json_size(value: Any) -> int:
    return len(json.dumps(value, default=str).encode())


def fit_columns(envelope: dict[str, Any]) -> dict[str, Any]:
    """Trim list and text columns to MAX_COLUMN_BYTES; record which were trimmed.

    Lists keep their first items (time order for spans and logs), and a
    trimmed column is named in TruncatedColumns so the envelope never
    silently claims to be complete.
    """
    truncated = []
    for column in LIST_COLUMNS:
        items = envelope.get(column)
        if not isinstance(items, list) or _json_size(items) <= MAX_COLUMN_BYTES:
            continue
        # Halve, then grow back one at a time: lists hold at most a few hundred items.
        keep = len(items)
        while keep and _json_size(items[:keep]) > MAX_COLUMN_BYTES:
            keep //= 2
        while keep < len(items) and _json_size(items[: keep + 1]) <= MAX_COLUMN_BYTES:
            keep += 1
        envelope[column] = items[:keep]
        truncated.append(f"{column}:{keep}/{len(items)}")
    for column in TEXT_COLUMNS:
        text = envelope.get(column)
        if isinstance(text, str) and len(text.encode()) > MAX_COLUMN_BYTES:
            envelope[column] = text.encode()[:MAX_COLUMN_BYTES].decode(errors="ignore")
            truncated.append(column)
    envelope["TruncatedColumns"] = truncated
    return envelope


def to_record(row: dict[str, Any], curated_at: datetime) -> dict[str, Any]:
    """One query result row -> one Logs Ingestion record."""
    record: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, datetime):
            value = value.astimezone(UTC).isoformat()
        elif key in LIST_COLUMNS and isinstance(value, str):
            # Dynamic columns can come back as JSON text.
            value = json.loads(value) if value else []
        record[key] = value
    record["CuratedAt"] = curated_at.astimezone(UTC).isoformat()
    record["CuratorVersion"] = CURATOR_VERSION
    return fit_columns(record)


def query_envelopes(workspace_id: str, query: str, start: datetime) -> list[dict[str, Any]]:
    from azure.identity import DefaultAzureCredential
    from azure.monitor.query import LogsQueryClient, LogsQueryStatus

    client = LogsQueryClient(DefaultAzureCredential())
    # The function bounds every table itself; the timespan only has to cover it.
    response = client.query_workspace(
        workspace_id, query, timespan=(start - timedelta(hours=2), datetime.now(UTC))
    )
    if response.status != LogsQueryStatus.SUCCESS:
        raise RuntimeError(f"Envelope query incomplete: {response.partial_error}")
    table = response.tables[0]
    return [dict(zip(table.columns, row, strict=True)) for row in table.rows]


def upload(records: list[dict[str, Any]]) -> None:
    from azure.identity import DefaultAzureCredential
    from azure.monitor.ingestion import LogsIngestionClient

    client = LogsIngestionClient(
        endpoint=os.environ["LOGS_INGESTION_ENDPOINT"], credential=DefaultAzureCredential()
    )
    # The client splits the records into requests under the 1 MB limit.
    client.upload(
        rule_id=os.environ["DCR_IMMUTABLE_ID"],
        stream_name=os.environ.get("DCR_STREAM_NAME", f"Custom-{TABLE}"),
        logs=records,
    )


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Store one audit envelope per conversation turn.")
    parser.add_argument("--start", type=_parse_time, help="Window start (ISO 8601); backfill")
    parser.add_argument("--end", type=_parse_time, help="Window end (ISO 8601); backfill")
    parser.add_argument("--dry-run", action="store_true", help="Print envelopes, upload nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("azure").setLevel(logging.WARNING)

    now = datetime.now(UTC)
    if args.start and args.end:
        start, end = args.start, args.end
    else:
        start, end = curation_window(
            now,
            lag=timedelta(minutes=int(os.environ.get("LAG_MINUTES", "15"))),
            catchup=timedelta(minutes=int(os.environ.get("CATCHUP_MINUTES", "120"))),
        )
    function = os.environ.get("ENVELOPE_FUNCTION", "StssTurnEnvelopes")
    query = build_query(start, end, function)

    rows = query_envelopes(os.environ["LOG_ANALYTICS_WORKSPACE_ID"], query, start)
    records = [to_record(row, now) for row in rows]
    trimmed = sum(1 for r in records if r["TruncatedColumns"])
    logger.info(
        "Window %s .. %s: %d new envelope(s), %d trimmed",
        start.isoformat(),
        end.isoformat(),
        len(records),
        trimmed,
    )
    if args.dry_run:
        for record in records:
            print(json.dumps(record, default=str))
        return 0
    if records:
        upload(records)
        logger.info("Uploaded %d envelope(s) to %s", len(records), TABLE)
    return attach_feedback_traces(now)


def attach_feedback_traces(now: datetime) -> int:
    """Step 5: copy rated turns' envelopes into their rating records (feedback_traces.py)."""
    import feedback_traces

    workspace = os.environ["LOG_ANALYTICS_WORKSPACE_ID"]
    try:
        counts = feedback_traces.run_from_environment(
            lambda query, earliest: query_envelopes(workspace, query, earliest), now
        )
    except Exception:
        # The envelopes are stored; the pending ratings are tried again next run.
        logger.exception("Rated turns: could not attach their envelopes")
        return 1
    if counts is not None:
        logger.info(
            "Rated turns: %d envelope(s) attached, %d missing, %d still pending",
            counts[feedback_traces.COMPLETE],
            counts[feedback_traces.MISSING],
            counts[feedback_traces.PENDING],
        )
    return copy_feedback_to_phoenix(now)


def copy_feedback_to_phoenix(now: datetime) -> int:
    """Step 6: copy the ratings to the eval platform (phoenix_feedback.py)."""
    import phoenix_feedback

    try:
        counts = phoenix_feedback.run_from_environment(now)
    except Exception:
        # Retried next run: the rows stay "pending".
        logger.exception("Rated turns: could not copy their ratings to Phoenix")
        return 1
    if counts is not None:
        logger.info(
            "Rated turns: %d rating(s) copied to Phoenix, %d without a trace, "
            "%d pending, %d failed",
            counts[phoenix_feedback.SYNCED],
            counts[phoenix_feedback.MISSING],
            counts[phoenix_feedback.PENDING],
            counts["failed"],
        )
        if counts["failed"]:
            return 1
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent))
    sys.exit(main())
