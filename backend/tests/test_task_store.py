"""Task store for asynchronous requests: Table Storage over REST, or in-process."""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from stss_shared import task_store
from stss_shared.task_store import TaskRecord


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Table Storage configured; HTTP calls captured."""
    from stss_shared.config import get_settings

    monkeypatch.setenv("TASK_STORE_ENDPOINT", "https://apim.example.net/tables/")
    monkeypatch.setenv("TASK_STORE_TABLE", "supervisortasks")
    get_settings.cache_clear()
    client = AsyncMock()
    with (
        patch("stss_shared.task_store.httpx.AsyncClient") as cls,
        patch("stss_shared.task_store.azure_token", AsyncMock(return_value="storage-token")),
    ):
        cls.return_value.__aenter__.return_value = client
        yield client
    get_settings.cache_clear()


def _resp(status: int, body: dict | None = None) -> MagicMock:
    resp = MagicMock(status_code=status)
    resp.json.return_value = body or {}
    return resp


class TestTableStorage:
    @pytest.mark.asyncio
    async def test_save_upserts_the_entity_with_a_storage_token(self, table: AsyncMock) -> None:
        table.put.return_value = _resp(204)
        await task_store.save(TaskRecord(task_id="t-1", caller_oid="oid-1"))

        url = table.put.call_args.args[0]
        assert url == (
            "https://apim.example.net/tables/supervisortasks(PartitionKey='t-1',RowKey='task')"
        )
        headers = table.put.call_args.kwargs["headers"]
        assert headers["Authorization"] == "Bearer storage-token"
        assert headers["x-ms-version"]
        entity = table.put.call_args.kwargs["json"]
        assert entity["PartitionKey"] == "t-1"
        assert entity["caller_oid"] == "oid-1"
        assert entity["status"] == "submitted"

    @pytest.mark.asyncio
    async def test_keys_are_escaped(self, table: AsyncMock) -> None:
        table.get.return_value = _resp(404)
        await task_store.load("a'b/c")
        assert "PartitionKey='a%27%27b%2Fc'" in table.get.call_args.args[0]

    @pytest.mark.asyncio
    async def test_load_returns_the_record(self, table: AsyncMock) -> None:
        table.get.return_value = _resp(
            200,
            {
                "PartitionKey": "t-1",
                "RowKey": "task",
                "Timestamp": "2026-11-08T00:00:00Z",
                "task_id": "t-1",
                "caller_oid": "oid-1",
                "status": "completed",
                "content": "answer",
            },
        )
        record = await task_store.load("t-1")
        assert record is not None
        assert (record.status, record.content) == ("completed", "answer")

    @pytest.mark.asyncio
    async def test_missing_record_is_none(self, table: AsyncMock) -> None:
        table.get.return_value = _resp(404)
        assert await task_store.load("nope") is None

    @pytest.mark.asyncio
    async def test_errors_raise(self, table: AsyncMock) -> None:
        table.put.return_value = _resp(403)
        with pytest.raises(task_store.TaskStoreError, match="403"):
            await task_store.save(TaskRecord(task_id="t-1", caller_oid="oid-1"))

    @pytest.mark.asyncio
    async def test_long_answers_are_clipped_to_fit_a_property(self, table: AsyncMock) -> None:
        table.put.return_value = _resp(204)
        record = TaskRecord(task_id="t-1", caller_oid="o", content="x" * 100_000)
        await task_store.save(record)
        content = table.put.call_args.kwargs["json"]["content"]
        assert len(content) <= task_store.MAX_CONTENT_CHARS
        assert content.endswith("[answer truncated]")


class TestRecord:
    def test_pending_task_goes_stale(self) -> None:
        record = TaskRecord(task_id="t", caller_oid="o", accepted_at=time.time() - 700)
        assert record.is_stale(600)
        record.status = "completed"
        assert not record.is_stale(600)
