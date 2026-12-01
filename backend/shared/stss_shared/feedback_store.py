"""Answer ratings, kept after the conversation is deleted.

Each rating of a turn (PUT /conversations/{c}/turns/{t}/feedback) is stored
outside the user's history, so deleting the conversation, Forget everything
and the retention purge never remove it:

  Table FEEDBACK_STORE_TABLE (default "feedback"), one row per turn and user:
    PartitionKey <turn ID>, RowKey <user object ID>
    rating (up | down | none: cleared), rated_at, first_rated_at
    the user: caller_oid, caller_name (display name), caller_username (sign-in name)
    the turn: conversation_id, accepted_at, question_redacted and
      answer_redacted (see Redaction below), answer_sensitivity
    record_blob, and trace_status: "pending" until the audit envelope curator
      copies the turn's envelope (trace_blob, trace_at, trace_id), then
      "complete", or "missing" when no envelope appeared within a day of the turn.
    phoenix_status: "pending" after every rating change until the curator
      has copied the rating to the eval platform (Phoenix) as the trace's
      user_feedback annotation, then "synced" (phoenix_at, phoenix_trace_url),
      or "missing" when Phoenix has no trace for the turn.

  Blob container FEEDBACK_CONTAINER (default "feedback"):
    <oid>/<turn>.record.json  written here: the user, the question and answer
                              (redacted) with their labels, the memories used
                              (redacted), the agent workflow (each specialist
                              the supervisor routed to: agent, the question it
                              got and its answer, redacted, its labels) and
                              every rating change.
    <oid>/<turn>.trace.json   written by the curator: the turn's audit envelope
                              (route, spans, tool and model calls, tokens,
                              logs, security events).

The turn ID is chosen by the client, so it is unique only with the user's
object ID: both are in every key.

Redaction: every text kept here (question, answer, each step's question and
answer, the memories) goes through stss_shared.redaction.redact(), as the logs
do: tokens and JWTs, emails, US SSNs, card and phone numbers are masked. It
is not cut to the log limit: up to MAX_TEXT_CHARS (30,000) characters are
kept. Names and other free-text details are not detected, so the labels still
say how sensitive the text is. The table goes through the task
store's endpoint (TASK_STORE_ENDPOINT), the container through
FEEDBACK_BLOB_ENDPOINT; without them (tests) records are kept in-process.
"""

from __future__ import annotations

import json
import time
from email.utils import formatdate
from typing import Any
from urllib.parse import quote

import httpx

from . import conversation_store, task_store
from .auth import CallerContext
from .azure_auth import azure_token
from .config import get_settings
from .conversation_store import MAX_TEXT_CHARS, RATINGS
from .redaction import redact

SCHEMA_VERSION = "1"
NO_RATING = "none"
PENDING = "pending"
COMPLETE = "complete"
MISSING = "missing"

_STORAGE_SCOPE = "https://storage.azure.com/.default"
_BLOB_API_VERSION = "2021-08-06"
_SAVE_ATTEMPTS = 3


class FeedbackStoreError(Exception):
    """A rating could not be read or written."""


def record_blob_name(oid: str, turn_id: str) -> str:
    return f"{oid}/{turn_id}.record.json"


def trace_blob_name(oid: str, turn_id: str) -> str:
    return f"{oid}/{turn_id}.trace.json"


# --- Storage backends -------------------------------------------------------

_rows: dict[tuple[str, str], dict[str, Any]] = {}
_blobs: dict[str, tuple[bytes, str]] = {}  # name -> (content, ETag)


def _table() -> tuple[str, str] | None:
    s = get_settings()
    if not s.task_store_endpoint:
        return None
    return s.task_store_endpoint.rstrip("/"), s.feedback_store_table


def _container() -> str | None:
    s = get_settings()
    if not s.feedback_blob_endpoint:
        return None
    return f"{s.feedback_blob_endpoint.rstrip('/')}/{s.feedback_container}"


def _row_url(base: str, table: str, pk: str, rk: str) -> str:
    def key(value: str) -> str:
        return quote(value.replace("'", "''"), safe="")

    return f"{base}/{table}(PartitionKey='{key(pk)}',RowKey='{key(rk)}')"


async def _get_row(pk: str, rk: str) -> dict[str, Any] | None:
    target = _table()
    if target is None:
        row = _rows.get((pk, rk))
        return dict(row) if row else None
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(_row_url(*target, pk, rk), headers=await task_store._headers())
    except Exception as exc:  # noqa: BLE001
        raise FeedbackStoreError(f"Rating read failed: {exc}") from exc
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise FeedbackStoreError(f"Rating read failed ({resp.status_code})")
    return resp.json()


async def _put_row(row: dict[str, Any]) -> None:
    target = _table()
    if target is None:
        _rows[(row["PartitionKey"], row["RowKey"])] = dict(row)
        return
    url = _row_url(*target, row["PartitionKey"], row["RowKey"])
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.put(url, json=row, headers=await task_store._headers())
    except Exception as exc:  # noqa: BLE001
        raise FeedbackStoreError(f"Rating write failed: {exc}") from exc
    if resp.status_code not in (200, 201, 204):
        raise FeedbackStoreError(f"Rating write failed ({resp.status_code})")


async def _list_rows() -> list[dict[str, Any]]:
    target = _table()
    if target is None:
        return [dict(r) for _, r in sorted(_rows.items())]
    base, table = target
    params: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            while True:
                resp = await client.get(
                    f"{base}/{table}()", params=params, headers=await task_store._headers()
                )
                if resp.status_code != 200:
                    raise FeedbackStoreError(f"Rating query failed ({resp.status_code})")
                rows.extend(resp.json().get("value", []))
                next_pk = resp.headers.get("x-ms-continuation-NextPartitionKey")
                if not next_pk:
                    break
                params["NextPartitionKey"] = next_pk
                next_rk = resp.headers.get("x-ms-continuation-NextRowKey")
                if next_rk:
                    params["NextRowKey"] = next_rk
                else:
                    params.pop("NextRowKey", None)
    except FeedbackStoreError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise FeedbackStoreError(f"Rating query failed: {exc}") from exc
    return rows


async def _blob_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {await azure_token(_STORAGE_SCOPE)}",
        "x-ms-version": _BLOB_API_VERSION,
        "x-ms-date": formatdate(usegmt=True),
    }


async def _get_blob(name: str) -> tuple[bytes, str] | None:
    """The blob's content and ETag, or None if there is none."""
    container = _container()
    if container is None:
        return _blobs.get(name)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                f"{container}/{quote(name, safe='/')}", headers=await _blob_headers()
            )
    except Exception as exc:  # noqa: BLE001
        raise FeedbackStoreError(f"Rating record read failed: {exc}") from exc
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise FeedbackStoreError(f"Rating record read failed ({resp.status_code})")
    return resp.content, resp.headers.get("ETag", "")


async def _put_blob(name: str, content: bytes, etag: str | None) -> bool:
    """Write the blob if it is unchanged since read (`etag`; None = must not exist).

    False when someone else wrote it first (the caller reads it again).
    """
    container = _container()
    if container is None:
        current = _blobs.get(name)
        if (current[1] if current else None) != etag:
            return False
        _blobs[name] = (content, f'"{time.monotonic_ns()}"')
        return True
    headers = {
        **await _blob_headers(),
        "x-ms-blob-type": "BlockBlob",
        "Content-Type": "application/json",
        **({"If-Match": etag} if etag else {"If-None-Match": "*"}),
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.put(
                f"{container}/{quote(name, safe='/')}", content=content, headers=headers
            )
    except Exception as exc:  # noqa: BLE001
        raise FeedbackStoreError(f"Rating record write failed: {exc}") from exc
    if resp.status_code in (409, 412):
        return False
    if resp.status_code != 201:
        raise FeedbackStoreError(f"Rating record write failed ({resp.status_code})")
    return True


# --- Public API ---------------------------------------------------------------


def _redact(text: str) -> str:
    return redact(text, max_chars=MAX_TEXT_CHARS)


def redacted_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """The turn's snapshot with every text redacted (and named so)."""
    kept = {
        k: v for k, v in snapshot.items() if k not in ("question", "answer", "memories", "steps")
    }
    return {
        **kept,
        "question_redacted": _redact(snapshot["question"]),
        "answer_redacted": _redact(snapshot["answer"]),
        "memories_redacted": [_redact(m) for m in snapshot["memories"]],
        "steps": [
            {
                "agent": s["agent"],
                "question_redacted": _redact(s["question"]),
                "answer_redacted": _redact(s["answer"]),
                "labels": s["labels"],
            }
            for s in snapshot["steps"]
        ],
    }


def _user(caller: CallerContext) -> dict[str, str]:
    return {"oid": caller.oid, "name": caller.name, "username": caller.username}


async def _save_record(
    name: str, snapshot: dict[str, Any], user: dict[str, str], change: dict[str, Any]
) -> None:
    """Write the turn's record, adding this rating change to its history."""
    for _ in range(_SAVE_ATTEMPTS):
        current = await _get_blob(name)
        ratings: list[dict[str, Any]] = []
        if current is not None:
            try:
                ratings = list(json.loads(current[0]).get("ratings", []))
            except (ValueError, AttributeError):
                ratings = []  # unreadable: start its history again rather than fail
        record = {
            "schema_version": SCHEMA_VERSION,
            "user": user,
            **snapshot,
            "rating": change["rating"],
            "ratings": [*ratings, change],
        }
        content = json.dumps(record, ensure_ascii=False, indent=1).encode()
        if await _put_blob(name, content, current[1] if current else None):
            return
    raise FeedbackStoreError("Rating record write failed (changed while writing)")


async def rate_turn(
    caller: CallerContext,
    conversation_id: str,
    turn_id: str,
    rating: str | None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Rate one of the caller's turns ("up", "down", or None to clear the rating).

    Keeps the rating with the turn's question, answer and workflow, then shows
    it on the turn row. Returns the kept row, or None when the turn is not in
    the caller's history (someone else's, deleted, or never saved).
    """
    if rating is not None and rating not in RATINGS:
        raise ValueError(f"rating must be one of {RATINGS} or None")
    turn = await conversation_store.find_turn(caller.oid, conversation_id, turn_id)
    if turn is None:
        return None
    now = time.time() if now is None else now
    snapshot = redacted_snapshot(turn.snapshot())
    blob = record_blob_name(caller.oid, turn_id)
    change = {"rating": rating or NO_RATING, "rated_at": float(now)}

    # The kept records first: if they cannot be written, the turn row is not changed.
    await _save_record(blob, snapshot, _user(caller), change)
    existing = await _get_row(turn_id, caller.oid) or {}
    row = {
        "PartitionKey": turn_id,
        "RowKey": caller.oid,
        "caller_oid": caller.oid,
        "caller_name": caller.name,
        "caller_username": caller.username,
        "conversation_id": conversation_id,
        "turn_id": turn_id,
        "accepted_at": snapshot["accepted_at"],
        "rating": change["rating"],
        "rated_at": float(now),
        "first_rated_at": float(existing.get("first_rated_at", now)),
        "question_redacted": snapshot["question_redacted"],
        "answer_redacted": snapshot["answer_redacted"],
        "answer_sensitivity": snapshot["answer_labels"]["sensitivity"],
        "record_blob": blob,
        # Kept as the curator left them; a new row waits for the turn's envelope.
        "trace_status": str(existing.get("trace_status", PENDING)),
        **{k: existing[k] for k in ("trace_blob", "trace_at", "trace_id") if k in existing},
        # Every change is copied to the eval platform as the trace's
        # user_feedback annotation (curator, phoenix_feedback.py).
        "phoenix_status": PENDING,
    }
    await _put_row(row)
    await conversation_store.set_turn_rating(turn, rating, now)
    return _public(row)


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in ("PartitionKey", "RowKey", "Timestamp")}


async def ratings() -> list[dict[str, Any]]:
    """Every kept rating (operators and analysis; never exposed through the API)."""
    return [
        _public({k: v for k, v in r.items() if not k.startswith("odata.")})
        for r in await _list_rows()
    ]


async def record(oid: str, turn_id: str) -> dict[str, Any] | None:
    """A rating's record blob (the turn's workflow and rating history), if any."""
    current = await _get_blob(record_blob_name(oid, turn_id))
    return json.loads(current[0]) if current else None
