"""The documents index definition (stss_shared.doc_index): the one contract
between the two document ingestion paths, backend/ingestion_local and
backend/ingest_docs."""

from __future__ import annotations

import asyncio
import json
import tomllib
from pathlib import Path

import httpx
import pytest
from stss_shared import doc_index

BACKEND = Path(__file__).resolve().parents[1]


class TestDefinition:
    fields = {f["name"]: f for f in doc_index.index_schema("hr-docs")["fields"]}

    def test_vector_dimensions(self) -> None:
        # text-embedding-3-small.
        assert doc_index.vector_dimensions() == 1536
        assert self.fields["contentVector"]["dimensions"] == 1536

    def test_acl_and_source_fields_are_filterable(self) -> None:
        # group_ids trims results to the caller; deletes find a blob's documents by source_blob.
        assert self.fields["group_ids"]["filterable"] is True
        assert self.fields["source_blob"]["filterable"] is True

    def test_each_index_has_its_own_copy(self) -> None:
        a = doc_index.index_schema("docs-a")
        b = doc_index.index_schema("docs-b")
        assert (a["name"], b["name"]) == ("docs-a", "docs-b")
        assert a["fields"] == b["fields"]
        a["fields"].append({"name": "extra"})
        assert a["fields"] != b["fields"]  # nothing shared

    def test_packaged_with_stss_shared(self) -> None:
        # The Function's package installs stss_shared without the source tree.
        project = tomllib.loads((BACKEND / "shared" / "pyproject.toml").read_text())
        assert "data/*.json" in project["tool"]["setuptools"]["package-data"]["stss_shared"]

    def test_one_copy_only(self) -> None:
        copies = [p for p in BACKEND.rglob("doc_index_schema.json") if "build" not in p.parts]
        assert copies == [BACKEND / "shared" / "stss_shared" / "data" / "doc_index_schema.json"]


class TestIndexName:
    def test_valid(self) -> None:
        assert doc_index.index_name(" hr-docs-v2 ") == "hr-docs-v2"

    @pytest.mark.parametrize("name", ["Bad", "a_b", "-a", "a-", "a--b", "x" * 129, ""])
    def test_invalid_fails_before_any_request(self, name: str) -> None:
        with pytest.raises(doc_index.IndexNameError, match="Invalid index name"):
            doc_index.index_name(name)


def _create(status: int, seen: list[httpx.Request], name: str = "hr-docs") -> int:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, text="boom" if status >= 400 else "")

    async def run() -> int:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await doc_index.create_index(
                "https://search.example/", name, {"api-key": "k"}, client=client
            )

    return asyncio.run(run())


class TestCreateIndex:
    @pytest.mark.parametrize("status", [201, 204])
    def test_puts_its_own_copy(self, status: int) -> None:
        seen: list[httpx.Request] = []
        assert _create(status, seen) == status
        (request,) = seen
        assert request.method == "PUT"
        assert str(request.url) == (
            "https://search.example/indexes/hr-docs?api-version=" + doc_index.SEARCH_API_VERSION
        )
        assert json.loads(request.content)["name"] == "hr-docs"

    def test_error_raises(self) -> None:
        with pytest.raises(httpx.HTTPStatusError):
            _create(403, [])

    def test_bad_name_sends_nothing(self) -> None:
        seen: list[httpx.Request] = []
        with pytest.raises(doc_index.IndexNameError):
            _create(201, seen, name="Bad_Name")
        assert seen == []


class TestCli:
    def test_needs_search_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SEARCH_ENDPOINT", raising=False)
        with pytest.raises(SystemExit) as exc:
            doc_index.main(["hr-docs"])
        assert exc.value.code == 2

    def test_bad_name_exits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SEARCH_ENDPOINT", "https://search.example")
        with pytest.raises(SystemExit) as exc:
            doc_index.main(["Bad"])
        assert exc.value.code == 2

    def test_api_key_header(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SEARCH_API_KEY", "secret")
        assert doc_index.search_headers()["api-key"] == "secret"
