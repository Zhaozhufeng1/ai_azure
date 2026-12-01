"""Long-term memory job (backend/memory_job): the scheduled build, and the
operators' index creation. Separate from document ingestion."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from stss_shared import memory_builder
from stss_shared.config import get_settings

JOB_DIR = Path(__file__).resolve().parents[1] / "memory_job"
_SPEC = importlib.util.spec_from_file_location("memory_job", JOB_DIR / "memory_job.py")
assert _SPEC and _SPEC.loader
job = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(job)

OK = {"built": 2, "items": 7, "failed": 0, "orphans": 1, "aborted": 0}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SEARCH_ENDPOINT", "https://gw.example/search")
    monkeypatch.setenv("MEMORY_INDEX_NAME", "user-lt-memory")
    monkeypatch.delenv("SEARCH_INDEX_NAME", raising=False)
    monkeypatch.delenv("SEARCH_API_KEY", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class TestIndexNames:
    def test_names_are_required(self) -> None:
        with pytest.raises(job.IndexNameError, match="no default"):
            job.index_names([])

    def test_in_order_without_duplicates(self) -> None:
        assert job.index_names(["b-lt", " a-lt", "b-lt"]) == ["b-lt", "a-lt"]

    @pytest.mark.parametrize("name", ["Bad", "a_b", "-a", "a-", "a--b", "x" * 129, ""])
    def test_invalid_name_fails_before_any_request(self, name: str) -> None:
        with pytest.raises(job.IndexNameError, match="Invalid index name"):
            job.index_names(["ok-lt", name])

    def test_documents_index_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with pytest.raises(job.IndexNameError, match="documents index"):
            job.index_names(["a-lt", "hr-docs"])
        monkeypatch.setenv("SEARCH_INDEX_NAME", "docs-v2")
        with pytest.raises(job.IndexNameError, match="documents index"):
            job.index_names(["docs-v2"])


class TestIndexSchema:
    def test_each_index_has_its_own_copy(self) -> None:
        a = job.index_schema("a-lt")
        b = job.index_schema("b-lt")
        assert (a["name"], b["name"]) == ("a-lt", "b-lt")
        assert a["fields"] == b["fields"]
        a["fields"].append({"name": "extra"})
        assert a["fields"] != b["fields"]  # nothing shared

    def test_the_template_names_no_index(self) -> None:
        assert json.loads(job.SCHEMA.read_text())["name"] == ""

    def test_template_has_the_fields_memory_store_uses(self) -> None:
        fields = {f["name"] for f in json.loads(job.SCHEMA.read_text())["fields"]}
        assert {
            "id",
            "oid",
            "conversation_id",
            "content",
            "contentVector",
            "source_agent",
            "source_group",
            "document_groups",
            "sensitivity",
            "created",
        } <= fields


class _Resp:
    def __init__(self, status: int) -> None:
        self.status_code = status
        self.text = "denied"


class _Client:
    """httpx.AsyncClient stand-in recording the PUT."""

    calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []
    status = 201

    def __init__(self, **_: Any) -> None:
        pass

    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    async def put(self, url: str, json: dict[str, Any], headers: dict[str, str]) -> _Resp:
        _Client.calls.append((url, json, headers))
        return _Resp(_Client.status)


class TestCreateIndexes:
    @pytest.fixture(autouse=True)
    def _client(self, monkeypatch: pytest.MonkeyPatch):
        _Client.calls = []
        _Client.status = 201
        monkeypatch.setattr(job.httpx, "AsyncClient", _Client)
        monkeypatch.setenv("SEARCH_API_KEY", "k")  # no Entra call in tests

    def test_put_sends_its_own_schema(self) -> None:
        assert asyncio.run(job.put_index("https://s.example/", "a-lt")) == "created"
        url, body, headers = _Client.calls[0]
        assert url == "https://s.example/indexes/a-lt?api-version=2024-07-01"
        assert body["name"] == "a-lt"
        assert headers["api-key"] == "k"

    def test_existing_index_is_updated(self) -> None:
        _Client.status = 204
        assert asyncio.run(job.put_index("https://s.example", "a-lt")) == "updated"

    def test_rejected_update_raises(self) -> None:
        _Client.status = 400
        with pytest.raises(RuntimeError, match="400"):
            asyncio.run(job.put_index("https://s.example", "a-lt"))

    def test_each_index_is_tried_and_failures_reported(self) -> None:
        async def put(endpoint: str, name: str) -> str:
            if name == "b-lt":
                raise RuntimeError("403")
            return "created"

        with patch.object(job, "put_index", side_effect=put) as mocked:
            failed = asyncio.run(job.create_indexes("https://s", ["a-lt", "b-lt", "c-lt"]))
        assert failed == ["b-lt"]
        assert [c.args[1] for c in mocked.call_args_list] == ["a-lt", "b-lt", "c-lt"]

    def test_cli_needs_the_search_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SEARCH_ENDPOINT")
        with pytest.raises(SystemExit) as exc:
            job.main(["create-index", "a-lt"])
        assert exc.value.code == 2
        assert _Client.calls == []

    def test_cli_rejects_a_bad_name_before_any_request(self) -> None:
        with pytest.raises(SystemExit) as exc:
            job.main(["create-index", "a-lt", "Bad_Name"])
        assert exc.value.code == 2
        assert _Client.calls == []

    def test_cli_exit_code_reports_failures(self) -> None:
        assert job.main(["create-index", "a-lt"]) == 0
        _Client.status = 403
        assert job.main(["create-index", "a-lt"]) == 1


class TestBuild:
    def _run(self, stats: dict[str, int] | None = None) -> tuple[int, AsyncMock]:
        build = AsyncMock(return_value=stats or OK)
        with patch.object(memory_builder, "build_memories", build):
            return asyncio.run(job.build()), build

    def test_a_clean_run_exits_0(self) -> None:
        code, build = self._run()
        assert code == 0
        build.assert_awaited_once()

    def test_a_failed_conversation_exits_1(self) -> None:
        assert self._run({**OK, "failed": 1})[0] == 1

    def test_a_run_that_could_not_start_exits_1(self) -> None:
        assert self._run({**OK, "built": 0, "aborted": 1})[0] == 1

    def test_no_index_name_builds_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("MEMORY_INDEX_NAME")
        get_settings.cache_clear()
        code, build = self._run()
        assert code == 1
        build.assert_not_awaited()

    def test_no_search_endpoint_builds_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without it memory_store would keep items in-process: lost at exit."""
        monkeypatch.delenv("SEARCH_ENDPOINT")
        get_settings.cache_clear()
        code, build = self._run()
        assert code == 1
        build.assert_not_awaited()

    def test_build_is_the_default_command(self) -> None:
        with (
            patch.object(job, "_setup_telemetry") as telemetry,
            patch.object(job, "build", AsyncMock(return_value=0)) as build,
        ):
            assert job.main([]) == 0
            assert job.main(["build"]) == 0
        assert build.await_count == 2
        assert telemetry.call_count == 2


class TestImage:
    def test_dockerfile_runs_the_build_with_the_schema(self) -> None:
        docker = (JOB_DIR / "Dockerfile").read_text()
        assert 'CMD ["python", "/app/job/memory_job.py", "build"]' in docker
        assert "memory_job/memory_index_schema.json" in docker
        assert "USER nobody" in docker


def test_builder_reports_a_run_that_could_not_start() -> None:
    with patch.object(
        memory_builder.conversation_store,
        "all_conversations",
        AsyncMock(side_effect=RuntimeError("403")),
    ):
        stats = asyncio.run(memory_builder.build_memories(llm=object(), now=0.0))
    assert stats["aborted"] == 1 and stats["built"] == 0
