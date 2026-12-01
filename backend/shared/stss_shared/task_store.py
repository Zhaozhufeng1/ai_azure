"""State of asynchronous user requests (POST /a2a/tasks -> 202, GET /a2a/tasks/{id}).

The entry agent accepts a request, records it as `submitted` and queues it on
Service Bus; its inbox worker moves it to `working` and then `completed` or
`failed`. Any replica can answer GET, so the state lives in Azure Table Storage,
not in memory.

Table Storage is called over REST with the app's managed identity token
(Storage Table Data Contributor on the one table). TASK_STORE_ENDPOINT may be
the account's table endpoint or its APIM facade; requests are the same.

Without TASK_STORE_ENDPOINT (local dev, tests) records are kept in-process,
which only works with a single replica.

Records hold the caller's object ID so only that caller can read the result,
and never a token.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from email.utils import formatdate
from typing import Any
from urllib.parse import quote

import httpx

from .azure_auth import azure_token
from .config import get_settings

_STORAGE_SCOPE = "https://storage.azure.com/.default"
_TABLES_API_VERSION = "2019-02-02"
_ROW_KEY = "task"
# A Table Storage string property holds at most 64 KiB (32K UTF-16 characters).
MAX_CONTENT_CHARS = 30_000

SUBMITTED = "submitted"
WORKING = "working"
COMPLETED = "completed"
FAILED = "failed"
PENDING_STATES = (SUBMITTED, WORKING)


class TaskStoreError(Exception):
    """The task store could not be read or written."""


@dataclass
class TaskRecord:
    task_id: str
    caller_oid: str
    status: str = SUBMITTED
    content: str = ""
    error: str = ""
    # JSON list: the memory items the answer drew on ("Memories used").
    memories: str = ""
    conversation_id: str = ""
    turn_id: str = ""
    accepted_at: float = 0.0  # epoch seconds
    updated_at: float = 0.0

    def is_stale(self, timeout_seconds: int, now: float | None = None) -> bool:
        """True if the task is still pending long after it was accepted."""
        now = time.time() if now is None else now
        return self.status in PENDING_STATES and now - self.accepted_at > timeout_seconds


def _clip(text: str) -> str:
    if len(text) <= MAX_CONTENT_CHARS:
        return text
    return text[: MAX_CONTENT_CHARS - 20] + "\n\n[answer truncated]"


_memory: dict[str, dict[str, Any]] = {}


def _entity_url(endpoint: str, table: str, task_id: str) -> str:
    # Keys are quoted for OData ('' escapes a quote) and the URL.
    pk = quote(task_id.replace("'", "''"), safe="")
    return f"{endpoint.rstrip('/')}/{table}(PartitionKey='{pk}',RowKey='{_ROW_KEY}')"


async def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {await azure_token(_STORAGE_SCOPE)}",
        "x-ms-version": _TABLES_API_VERSION,
        "x-ms-date": formatdate(usegmt=True),
        "Accept": "application/json;odata=nometadata",
        "Content-Type": "application/json",
        "DataServiceVersion": "3.0;NetFx",
        "MaxDataServiceVersion": "3.0;NetFx",
    }


async def save(record: TaskRecord) -> None:
    """Insert or replace the record."""
    record.updated_at = time.time()
    record.content = _clip(record.content)
    record.error = _clip(record.error)
    data = asdict(record)
    s = get_settings()
    if not s.task_store_endpoint:
        _memory[record.task_id] = data
        return

    entity = {"PartitionKey": record.task_id, "RowKey": _ROW_KEY, **data}
    url = _entity_url(s.task_store_endpoint, s.task_store_table, record.task_id)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.put(url, json=entity, headers=await _headers())
    except Exception as exc:  # noqa: BLE001
        raise TaskStoreError(f"Task store write failed: {exc}") from exc
    if resp.status_code not in (200, 201, 204):
        raise TaskStoreError(f"Task store write failed ({resp.status_code})")


async def load(task_id: str) -> TaskRecord | None:
    """The record for `task_id`, or None if there is none."""
    s = get_settings()
    if not s.task_store_endpoint:
        data = _memory.get(task_id)
        return TaskRecord(**data) if data else None

    url = _entity_url(s.task_store_endpoint, s.task_store_table, task_id)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(url, headers=await _headers())
    except Exception as exc:  # noqa: BLE001
        raise TaskStoreError(f"Task store read failed: {exc}") from exc
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise TaskStoreError(f"Task store read failed ({resp.status_code})")
    entity = resp.json()
    fields = TaskRecord.__dataclass_fields__
    return TaskRecord(**{k: v for k, v in entity.items() if k in fields})


async def update(task_id: str, **changes: Any) -> TaskRecord | None:
    """Apply `changes` to an existing record; None if there is no record."""
    record = await load(task_id)
    if record is None:
        return None
    for key, value in changes.items():
        setattr(record, key, value)
    await save(record)
    return record
