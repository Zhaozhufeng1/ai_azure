"""Long-term memory per user (plan phase 3: docs/plans/conversation-history-and-memory.md).

Memory items are short facts distilled from a conversation once it is
SHORT_TERM_DAYS old (memory_builder.py), kept until the conversation is
HISTORY_RETENTION_DAYS old, and offered as background context through the
same rule as every other piece (labels.may_receive). Opt-in per user
(conversation_store.memory_enabled).

Each item comes from ONE source agent's replies in one conversation (or from
the user's own general prompts, source "user"), so it has exact labels:
source_agent, source_group, document_groups, sensitivity.

Azure AI Search index MEMORY_INDEX_NAME (no default: Terraform
var.memory_index_name), created by operators (`make memory-index`, from its
own copy of memory_job/memory_index_schema.json), reached through
SEARCH_ENDPOINT (the APIM /search facade) with the caller's managed identity:
the memory job writes items (upsert, delete_orphans), the supervisor searches
and deletes them with the user's history. Terraform gives each Search Index
Data Contributor on this index only.

The search filter does what can be done in the index: the caller's own items
(oid), within retention, and only items whose every document group the caller
is in now. The per-destination part of the rule (source group, sensitivity) is
applied to the returned items by context.assemble, with the same code as for
history pieces.

Without SEARCH_ENDPOINT (local dev, tests) items are kept in-process.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from typing import Any

import httpx

from . import azure_auth
from .config import get_settings
from .conversation_store import Piece
from .labels import LEVELS, Labels, group_of

logger = logging.getLogger(__name__)

DAY = 86_400
API_VERSION = "2024-07-01"
SEARCH_SCOPE = "https://search.azure.com/.default"
MAX_ITEM_CHARS = 500
BATCH = 500
_GROUP = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class MemoryStoreError(Exception):
    """Memory could not be read or written."""


_memory: dict[str, dict[str, Any]] = {}


def _configured() -> tuple[str, str] | None:
    """(endpoint, index), or None for the in-process store (no SEARCH_ENDPOINT).

    MEMORY_INDEX_NAME has no default: with an endpoint but no name, memory
    fails closed (MemoryStoreError) instead of guessing an index or silently
    keeping items in-process.
    """
    s = get_settings()
    if not s.search_endpoint:
        return None
    if not s.memory_index_name:
        raise MemoryStoreError("MEMORY_INDEX_NAME is not set")
    return s.search_endpoint.rstrip("/"), s.memory_index_name


def item_id(oid: str, conversation_id: str, agent: str, n: int) -> str:
    """Index key (letters, digits, '-', '_' only)."""
    digest = hashlib.sha256(f"{oid}|{conversation_id}|{agent}|{n}".encode()).hexdigest()
    return digest[:40]


def _odata(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _groups_filter(caller_groups: list[str]) -> str:
    groups = [g for g in caller_groups or [] if _GROUP.match(g)]
    if not groups:
        return "not document_groups/any()"
    return f"document_groups/all(g: search.in(g, {_odata(','.join(groups))}))"


async def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {await azure_auth.azure_token(SEARCH_SCOPE)}",
        "Content-Type": "application/json",
    }


async def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
    target = _configured()
    assert target is not None
    base, index = target
    url = f"{base}/indexes/{index}/docs/{path}?api-version={API_VERSION}"
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(url, json=body, headers=await _headers())
    except Exception as exc:  # noqa: BLE001
        raise MemoryStoreError(f"Memory {path} failed: {exc}") from exc
    if resp.status_code == 404:
        raise MemoryStoreError(f"Memory index {index} does not exist")
    if resp.status_code not in (200, 201, 207):
        raise MemoryStoreError(f"Memory {path} failed ({resp.status_code})")
    return resp.json()


def _doc(labels: Labels, *, oid: str, conversation_id: str, created: float) -> dict[str, Any]:
    return {
        "oid": oid,
        "conversation_id": conversation_id,
        "source_agent": labels.source_agent,
        "source_group": group_of(labels.source_agent),
        "document_groups": list(labels.document_groups),
        "sensitivity": labels.sensitivity,
        "created": float(created),
    }


async def upsert(
    oid: str,
    conversation_id: str,
    items: list[tuple[str, Labels, list[float]]],
    *,
    created: float,
) -> int:
    """Store items (text, labels, embedding) of one conversation."""
    docs = []
    counters: dict[str, int] = {}
    for text, labels, vector in items:
        n = counters.get(labels.source_agent, 0)
        counters[labels.source_agent] = n + 1
        docs.append(
            {
                "id": item_id(oid, conversation_id, labels.source_agent, n),
                "content": text[:MAX_ITEM_CHARS],
                "contentVector": vector,
                **_doc(labels, oid=oid, conversation_id=conversation_id, created=created),
            }
        )
    if not docs:
        return 0
    if _configured() is None:
        for d in docs:
            _memory[d["id"]] = d
        return len(docs)
    for start in range(0, len(docs), BATCH):
        batch = [{"@search.action": "mergeOrUpload", **d} for d in docs[start : start + BATCH]]
        await _post("index", {"value": batch})
    return len(docs)


async def _ids(filter_: str) -> list[dict[str, Any]]:
    """id, oid and conversation_id of every item matching the filter."""
    if _configured() is None:
        raise NotImplementedError
    found: list[dict[str, Any]] = []
    skip = 0
    while True:
        page = await _post(
            "search",
            {
                "search": "*",
                "filter": filter_,
                "select": "id,oid,conversation_id",
                "top": 1000,
                "skip": skip,
            },
        )
        values = page.get("value", [])
        found.extend(values)
        if len(values) < 1000 or skip >= 99_000:
            return found
        skip += 1000


async def _delete_ids(ids: list[str]) -> int:
    if not ids:
        return 0
    for start in range(0, len(ids), BATCH):
        batch = [{"@search.action": "delete", "id": i} for i in ids[start : start + BATCH]]
        await _post("index", {"value": batch})
    return len(ids)


async def delete_conversation(oid: str, conversation_id: str) -> int:
    """Delete the memory items of one of the caller's conversations."""
    if _configured() is None:
        doomed = [
            k
            for k, d in _memory.items()
            if d["oid"] == oid and d["conversation_id"] == conversation_id
        ]
        for k in doomed:
            _memory.pop(k)
        return len(doomed)
    filt = f"oid eq {_odata(oid)} and conversation_id eq {_odata(conversation_id)}"
    try:
        return await _delete_ids([d["id"] for d in await _ids(filt)])
    except MemoryStoreError as exc:
        if "does not exist" in str(exc):
            return 0
        raise


async def delete_user(oid: str) -> int:
    """Delete every memory item of the caller."""
    if _configured() is None:
        doomed = [k for k, d in _memory.items() if d["oid"] == oid]
        for k in doomed:
            _memory.pop(k)
        return len(doomed)
    try:
        return await _delete_ids([d["id"] for d in await _ids(f"oid eq {_odata(oid)}")])
    except MemoryStoreError as exc:
        if "does not exist" in str(exc):
            return 0
        raise


async def delete_orphans(existing: set[tuple[str, str]], now: float | None = None) -> int:
    """Delete items whose conversation no longer exists, or past retention."""
    now = time.time() if now is None else now
    cutoff = now - get_settings().history_retention_days * DAY
    if _configured() is None:
        doomed = [
            k
            for k, d in _memory.items()
            if (d["oid"], d["conversation_id"]) not in existing or d["created"] < cutoff
        ]
        for k in doomed:
            _memory.pop(k)
        return len(doomed)
    try:
        items = await _ids("oid ne ''")
    except MemoryStoreError as exc:
        if "does not exist" in str(exc):
            return 0
        raise
    doomed = [d["id"] for d in items if (d.get("oid"), d.get("conversation_id")) not in existing]
    try:
        expired = await _ids(f"created lt {cutoff}")
    except MemoryStoreError:
        expired = []
    return await _delete_ids(sorted(set(doomed) | {d["id"] for d in expired}))


def _to_piece(d: dict[str, Any], score: float) -> Piece:
    sensitivity = str(d.get("sensitivity") or "")
    groups = d.get("document_groups")
    if sensitivity not in LEVELS or not isinstance(groups, list):
        labels = Labels(str(d.get("source_agent", "")), ("<unreadable>",), "restricted")
    else:
        labels = Labels(str(d.get("source_agent", "")), tuple(str(g) for g in groups), sensitivity)
    return Piece(
        kind="memory",
        conversation_id=str(d.get("conversation_id", "")),
        turn_id=str(d.get("id", "")),
        accepted_at=float(d.get("created", 0.0)),
        text=str(d.get("content", "")),
        labels=labels,
        score=score,
    )


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2}


async def search(
    oid: str,
    query: str,
    vector: list[float] | None,
    caller_groups: list[str],
    *,
    now: float | None = None,
) -> list[Piece]:
    """The caller's memory items most relevant to `query` that they may still see.

    Candidates for every destination: the per-destination rule is applied by
    context.assemble.
    """
    s = get_settings()
    now = time.time() if now is None else now
    since = now - s.history_retention_days * DAY
    top = s.memory_candidates
    if _configured() is None:
        allowed_groups = set(caller_groups or [])
        words = _words(query)
        found = []
        for d in _memory.values():
            if d["oid"] != oid or d["created"] < since:
                continue
            if not set(d["document_groups"]) <= allowed_groups:
                continue
            overlap = len(words & _words(d["content"]))
            if overlap:
                found.append(_to_piece(d, float(overlap)))
        found.sort(key=lambda p: p.score, reverse=True)
        return found[:top]

    body: dict[str, Any] = {
        "search": query,
        "filter": (
            f"oid eq {_odata(oid)} and created ge {since}"
            f" and search.in(sensitivity, '{','.join(LEVELS)}')"
            f" and {_groups_filter(caller_groups)}"
        ),
        "select": "id,content,conversation_id,source_agent,document_groups,sensitivity,created",
        "top": top,
    }
    if vector:
        body["vectorQueries"] = [
            {"kind": "vector", "vector": vector, "fields": "contentVector", "k": top}
        ]
    result = await _post("search", body)
    return [_to_piece(d, float(d.get("@search.score", 0.0))) for d in result.get("value", [])]
