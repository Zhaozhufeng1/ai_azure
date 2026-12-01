"""Event-driven document ingestion (backend/ingest_docs): one blob event ->
the documents index. Independent of the other ingestion code: its only
contract is the shared index definition (test_doc_index.py)."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from stss_shared import doc_index

BACKEND = Path(__file__).resolve().parents[1]
# A unique module name: backend/ingest_docs (the folder) would shadow "ingest_docs".
_SPEC = importlib.util.spec_from_file_location(
    "ingest_docs_function", BACKEND / "ingest_docs" / "ingest_docs.py"
)
assert _SPEC and _SPEC.loader
ingest_docs = importlib.util.module_from_spec(_SPEC)
# Registered before it runs: its dataclasses look their module up in sys.modules.
sys.modules[_SPEC.name] = ingest_docs
_SPEC.loader.exec_module(ingest_docs)

GROUP = "1b4e28ba-2fa1-11d2-883f-0016d3cca427"
SUBJECT = "/blobServices/default/containers/hr-docs/blobs/policies/pto-policy.md"
SETTINGS = ingest_docs.IngestSettings(
    storage_docs_endpoint="https://gw.example/blob",
    search_endpoint="https://gw.example/search",
    search_index="hr-docs",
    vector_dimensions=3,
    max_chars=100,
)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


async def fake_token(scope: str) -> str:
    return f"token-for-{scope}"


# --- Fakes ------------------------------------------------------------------


class FakeBlobs:
    def __init__(self, blobs: dict[str, Any] | None = None) -> None:
        self.blobs = blobs or {}

    async def get(self, blob_name: str):
        return self.blobs.get(blob_name)


class FakeIndex:
    def __init__(self, docs: dict[str, dict[str, Any]] | None = None) -> None:
        self.docs = docs or {}

    async def ids_from_blob(self, blob_name: str) -> list[str]:
        return [i for i, d in self.docs.items() if d.get("source_blob") == blob_name]

    async def upsert(self, document: dict[str, Any]) -> None:
        self.docs[document["id"]] = document

    async def delete(self, ids: list[str]) -> None:
        for i in ids:
            self.docs.pop(i, None)


class FakeLlm:
    def __init__(self, dims: int = 3, error: Exception | None = None) -> None:
        self.dims = dims
        self.error = error
        self.calls: list[str] = []

    async def embed(self, text: str) -> list[float]:
        self.calls.append(text)
        if self.error:
            raise self.error
        return [0.1] * self.dims


def blob(name: str = "policies/pto-policy.md", text: str = "PTO: 25 days.", **metadata: str):
    meta = {"group_ids": "public", **metadata}
    return ingest_docs.Blob(name=name, content=text.encode("utf-8"), metadata=meta)


def ingestor(blobs=None, docs=None, llm=None):
    return ingest_docs.DocIngestor(SETTINGS, FakeBlobs(blobs), FakeIndex(docs), llm or FakeLlm())


# --- Helpers ----------------------------------------------------------------


class TestParseSubject:
    def test_nested_blob_name(self) -> None:
        assert ingest_docs.parse_subject(SUBJECT) == ("hr-docs", "policies/pto-policy.md")

    def test_not_a_blob_subject(self) -> None:
        with pytest.raises(ingest_docs.RejectedDocument):
            ingest_docs.parse_subject("/subscriptions/x/resourceGroups/y")


class TestGroupIds:
    def test_object_ids_and_public(self) -> None:
        raw = f"public, {GROUP.upper()} ,{GROUP}"
        assert ingest_docs.parse_group_ids(raw) == ["public", GROUP]

    @pytest.mark.parametrize("raw", [None, "", " , "])
    def test_missing_acl_is_refused(self, raw: str | None) -> None:
        with pytest.raises(ingest_docs.RejectedDocument, match="No group_ids"):
            ingest_docs.parse_group_ids(raw)

    def test_group_names_are_refused(self) -> None:
        # Tokens carry object IDs: a name would match no user.
        with pytest.raises(ingest_docs.RejectedDocument, match="hr-admins"):
            ingest_docs.parse_group_ids(f"{GROUP},hr-admins")


class TestDocumentKey:
    def test_metadata_document_id(self) -> None:
        assert ingest_docs.document_key("a/b.md", "hr-leave-policy-001") == "hr-leave-policy-001"

    def test_invalid_document_id(self) -> None:
        with pytest.raises(ingest_docs.RejectedDocument):
            ingest_docs.document_key("a/b.md", "bad id/with spaces")

    def test_derived_keys_are_valid_and_distinct(self) -> None:
        a = ingest_docs.document_key("a/b.md", None)
        b = ingest_docs.document_key("a-b.md", None)
        assert a != b
        assert ingest_docs._KEY.match(a) and ingest_docs._KEY.match(b)

    def test_very_long_name_is_hashed(self) -> None:
        key = ingest_docs.document_key("x" * 2000, None)
        assert key.startswith("blob-") and len(key) <= 1024


class TestTitleAndText:
    def test_title_is_percent_decoded(self) -> None:
        assert ingest_docs.document_title("Employee%20Handbook%20%E2%80%94%20Code", "x.md") == (
            "Employee Handbook — Code"
        )

    def test_title_defaults_to_file_name(self) -> None:
        assert ingest_docs.document_title(None, "policies/pto-policy.md") == "pto-policy"

    def test_binary_is_refused(self) -> None:
        with pytest.raises(ingest_docs.RejectedDocument, match="UTF-8"):
            ingest_docs.decode_text(b"\xff\xfe\x00\x01", 100)

    def test_too_large_is_refused(self) -> None:
        with pytest.raises(ingest_docs.RejectedDocument, match="more than 10"):
            ingest_docs.decode_text(b"x" * 11, 10)


# --- The handler ------------------------------------------------------------


class TestHandleEvent:
    def test_created_blob_is_indexed(self) -> None:
        ing = ingestor({"policies/pto-policy.md": blob(document_id="hr-leave-policy-001")})
        out = run(ing.handle_event(ingest_docs.BLOB_CREATED, SUBJECT))
        assert out.action == "indexed" and out.document_id == "hr-leave-policy-001"
        doc = ing._index.docs["hr-leave-policy-001"]
        assert doc["group_ids"] == ["public"]
        assert doc["source_blob"] == "policies/pto-policy.md"
        assert doc["contentVector"] == [0.1, 0.1, 0.1]
        assert doc["title"] == "pto-policy"

    def test_deleted_blob_removes_its_documents(self) -> None:
        docs = {
            "hr-leave-policy-001": {"source_blob": "policies/pto-policy.md"},
            "other": {"source_blob": "handbook/code-of-conduct.md"},
        }
        ing = ingestor({}, docs)
        out = run(ing.handle_event(ingest_docs.BLOB_DELETED, SUBJECT))
        assert out.action == "removed" and out.removed == ("hr-leave-policy-001",)
        assert list(ing._index.docs) == ["other"]

    def test_current_state_wins_over_the_event_type(self) -> None:
        # A late BlobCreated for a blob deleted since: nothing is indexed.
        ing = ingestor({}, {"d": {"source_blob": "policies/pto-policy.md"}})
        out = run(ing.handle_event(ingest_docs.BLOB_CREATED, SUBJECT))
        assert out.action == "removed" and ing._index.docs == {}
        # A late BlobDeleted for a blob uploaded again since: it stays indexed.
        ing = ingestor({"policies/pto-policy.md": blob()})
        out = run(ing.handle_event(ingest_docs.BLOB_DELETED, SUBJECT))
        assert out.action == "indexed"

    def test_redelivery_is_idempotent(self) -> None:
        ing = ingestor({"policies/pto-policy.md": blob(document_id="d1")})
        run(ing.handle_event(ingest_docs.BLOB_CREATED, SUBJECT))
        run(ing.handle_event(ingest_docs.BLOB_CREATED, SUBJECT))
        assert list(ing._index.docs) == ["d1"]

    def test_changed_document_id_replaces_the_old_document(self) -> None:
        ing = ingestor(
            {"policies/pto-policy.md": blob(document_id="new")},
            {"old": {"source_blob": "policies/pto-policy.md"}},
        )
        out = run(ing.handle_event(ingest_docs.BLOB_CREATED, SUBJECT))
        assert out.removed == ("old",) and list(ing._index.docs) == ["new"]

    @pytest.mark.parametrize(
        "bad",
        [
            {"group_ids": ""},
            {"group_ids": "hr-admins"},
            {"document_id": "not a key"},
        ],
    )
    def test_bad_metadata_fails_closed(self, bad: dict[str, str]) -> None:
        # The earlier document from this blob must not stay searchable.
        llm = FakeLlm()
        ing = ingestor(
            {"policies/pto-policy.md": blob(**bad)},
            {"d": {"source_blob": "policies/pto-policy.md"}},
            llm,
        )
        out = run(ing.handle_event(ingest_docs.BLOB_CREATED, SUBJECT))
        assert out.action == "rejected" and out.removed == ("d",)
        assert ing._index.docs == {} and llm.calls == []

    def test_wrong_embedding_size_fails_closed(self) -> None:
        ing = ingestor({"policies/pto-policy.md": blob()}, llm=FakeLlm(dims=5))
        out = run(ing.handle_event(ingest_docs.BLOB_CREATED, SUBJECT))
        assert out.action == "rejected" and "dimensions" in out.reason

    def test_embedding_failure_raises_for_a_retry(self) -> None:
        # e.g. the kill switch or APIM 429: Event Grid must redeliver.
        llm = FakeLlm(error=RuntimeError("Disabled by kill switch"))
        ing = ingestor({"policies/pto-policy.md": blob()}, llm=llm)
        with pytest.raises(RuntimeError, match="kill switch"):
            run(ing.handle_event(ingest_docs.BLOB_CREATED, SUBJECT))
        assert ing._index.docs == {}

    @pytest.mark.parametrize(
        ("event_type", "subject"),
        [
            (ingest_docs.BLOB_CREATED, "/blobServices/default/containers/other/blobs/a.md"),
            ("Microsoft.Storage.BlobTierChanged", SUBJECT),
            (ingest_docs.BLOB_CREATED, "not-a-subject"),
        ],
    )
    def test_other_events_are_ignored(self, event_type: str, subject: str) -> None:
        ing = ingestor({"policies/pto-policy.md": blob()})
        assert run(ing.handle_event(event_type, subject)).action == "ignored"
        assert ing._index.docs == {}


# --- Queue messages (Event Grid -> doc-events) ------------------------------


def _event(**fields: Any) -> dict[str, Any]:
    event = {
        "id": "e-1",
        "eventType": ingest_docs.BLOB_CREATED,
        "subject": SUBJECT,
        "data": {"url": "https://st.example/hr-docs/policies/pto-policy.md"},
    }
    event.update(fields)
    return event


class TestParseQueueMessage:
    def test_event_grid_schema(self) -> None:
        event = ingest_docs.parse_queue_message(json.dumps(_event()).encode())
        assert event == ingest_docs.BlobEvent("e-1", ingest_docs.BLOB_CREATED, SUBJECT)

    def test_base64_encoded(self) -> None:
        body = base64.b64encode(json.dumps(_event()).encode())
        assert ingest_docs.parse_queue_message(body).subject == SUBJECT

    def test_cloud_events_schema(self) -> None:
        body = json.dumps({"id": "c-1", "type": ingest_docs.BLOB_DELETED, "subject": SUBJECT})
        event = ingest_docs.parse_queue_message(body)
        assert (event.id, event.event_type) == ("c-1", ingest_docs.BLOB_DELETED)

    @pytest.mark.parametrize(
        "body",
        [
            b"not json at all",
            b"{broken",
            json.dumps([_event()]).encode(),  # a batch, not one event
            json.dumps(_event(subject=None)).encode(),
            json.dumps({"id": "x", "subject": SUBJECT}).encode(),
        ],
    )
    def test_malformed(self, body: bytes) -> None:
        with pytest.raises(ingest_docs.MalformedEvent):
            ingest_docs.parse_queue_message(body)

    def test_parsed_event_drives_the_handler(self) -> None:
        ing = ingestor({"policies/pto-policy.md": blob()})
        event = ingest_docs.parse_queue_message(json.dumps(_event()).encode())
        assert run(ing.handle_event(event.event_type, event.subject)).action == "indexed"


# --- HTTP clients (APIM facades) --------------------------------------------


class TestBlobReader:
    def test_reads_content_and_metadata(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                content=b"hello",
                headers={"x-ms-meta-group_ids": "public", "x-ms-meta-Title": "T%20x"},
            )

        reader = ingest_docs.BlobReader(SETTINGS, fake_token, httpx.MockTransport(handler))
        got = run(reader.get("policies/pto policy.md"))
        assert got.content == b"hello"
        assert got.metadata == {"group_ids": "public", "title": "T%20x"}
        req = seen[0]
        assert str(req.url) == "https://gw.example/blob/hr-docs/policies/pto%20policy.md"
        assert req.headers["Authorization"] == "Bearer token-for-https://storage.azure.com/.default"
        assert req.headers["x-ms-version"] == ingest_docs.STORAGE_API_VERSION

    def test_missing_blob_is_none(self) -> None:
        reader = ingest_docs.BlobReader(
            SETTINGS, fake_token, httpx.MockTransport(lambda r: httpx.Response(404))
        )
        assert run(reader.get("gone.md")) is None

    @pytest.mark.parametrize("status", [429, 503])
    def test_throttling_and_outages_are_transient(self, status: int) -> None:
        reader = ingest_docs.BlobReader(
            SETTINGS, fake_token, httpx.MockTransport(lambda r: httpx.Response(status))
        )
        with pytest.raises(ingest_docs.TransientError):
            run(reader.get("a.md"))


class TestSearchIndex:
    def test_find_upsert_delete(self) -> None:
        bodies: list[tuple[str, dict[str, Any]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            bodies.append((request.url.path, body))
            if request.url.path.endswith("/docs/search"):
                return httpx.Response(200, json={"value": [{"id": "d1"}, {"id": "d2"}]})
            return httpx.Response(
                200, json={"value": [{"key": a["id"], "status": True} for a in body["value"]]}
            )

        index = ingest_docs.SearchIndex(SETTINGS, fake_token, httpx.MockTransport(handler))
        assert run(index.ids_from_blob("it's.md")) == ["d1", "d2"]
        run(index.upsert({"id": "d1", "title": "t"}))
        run(index.delete(["d2"]))
        run(index.delete([]))  # nothing sent

        assert len(bodies) == 3
        path, search = bodies[0]
        assert path == "/search/indexes/hr-docs/docs/search"
        assert search["filter"] == "source_blob eq 'it''s.md'"  # OData quote escaped
        assert bodies[1][1]["value"][0]["@search.action"] == "mergeOrUpload"
        assert bodies[2][1]["value"] == [{"@search.action": "delete", "id": "d2"}]

    def test_rejected_action_raises(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                207, json={"value": [{"key": "d1", "status": False, "errorMessage": "bad"}]}
            )

        index = ingest_docs.SearchIndex(SETTINGS, fake_token, httpx.MockTransport(handler))
        with pytest.raises(ingest_docs.TransientError, match="bad"):
            run(index.upsert({"id": "d1"}))


# --- Settings and the shared index definition -------------------------------


class TestSettings:
    def test_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("STORAGE_DOCS_ENDPOINT", "https://gw.example/blob/")
        monkeypatch.setenv("SEARCH_ENDPOINT", "https://gw.example/search")
        monkeypatch.delenv("SEARCH_INDEX_NAME", raising=False)
        s = ingest_docs.IngestSettings.from_env()
        assert s.storage_docs_endpoint == "https://gw.example/blob"
        assert s.search_index == "hr-docs" and s.container == "hr-docs"

    def test_missing_endpoints(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("STORAGE_DOCS_ENDPOINT", raising=False)
        monkeypatch.delenv("SEARCH_ENDPOINT", raising=False)
        with pytest.raises(RuntimeError, match="STORAGE_DOCS_ENDPOINT, SEARCH_ENDPOINT"):
            ingest_docs.IngestSettings.from_env()


class TestIndexDefinition:
    def test_vector_size_from_the_shared_definition(self) -> None:
        assert ingest_docs.DEFAULT_VECTOR_DIMENSIONS == doc_index.vector_dimensions()
