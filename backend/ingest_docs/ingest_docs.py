"""Event-driven document ingestion: one blob in the docs container -> the documents index.

Runs in an Azure Function (function_app.py, `func-<prefix>-doc-ingest`) with
a storage queue trigger. Event Grid writes every BlobCreated and BlobDeleted
event in the `hr-docs` container of the docs storage account to the queue
`doc-events` (pull, not push: the Function has no inbound trigger endpoint and
no function key). A failed message becomes visible again and is retried; after
the host's maxDequeueCount it moves to `doc-events-poison`
(infra/modules/doc_ingest, host.json).

Independent of the other ingestion code: the only contract is the documents
index definition, stss_shared.doc_index (its fields and vector size). The
index is created by operators (`make doc-index`), never by the Function.

What one event does
-------------------
Event Grid and the queue deliver at least once and do not keep order, so the event type is
only a hint: the handler reads the blob's *current* state and makes the index
match it, which makes every delivery idempotent.

  blob exists     read its metadata and text, embed the text (APIM /openai),
                  upsert one index document, and remove any other document
                  that came from the same blob (its document_id changed)
  blob is gone    remove every index document that came from it

Index documents carry `source_blob` (the blob's name in the container), which
is how a delete finds them: the blob, and its metadata, no longer exist.

The blob's metadata is its access control, set by whoever uploads it (the
uploader needs Storage Blob Data Contributor, so that role is the ingestion
authority):
  group_ids    required: comma-separated Entra group object IDs, or "public"
  document_id  optional: the index key (default: derived from the blob name)
  title        optional, percent-encoded (metadata is ASCII-only HTTP headers)

Fail closed: a blob whose ACL is missing or invalid, that is not UTF-8 text,
or is too large to embed is *not* indexed, and any earlier document from it is
removed (it must not stay searchable under an ACL that no longer applies).
These are permanent: the event is acknowledged, not retried. Transient errors
(HTTP 429 / 5xx, network, an engaged kill switch) raise, so the queue
message is retried.

Every call goes through the APIM facades with the Function's own managed
identity: /blob (read the docs container), /search (the documents index:
Search Index Data Contributor on that index only), /openai (Agent app role).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote, unquote

import httpx
from stss_shared.doc_index import SEARCH_API_VERSION, vector_dimensions

logger = logging.getLogger("ingest_docs")

# Entra (OAuth) requests to Blob Storage need x-ms-version 2017-11-09 or later.
STORAGE_API_VERSION = "2023-11-03"
STORAGE_SCOPE = "https://storage.azure.com/.default"
SEARCH_SCOPE = "https://search.azure.com/.default"

DOCS_CONTAINER = "hr-docs"
PUBLIC_GROUP = "public"
BLOB_CREATED = "Microsoft.Storage.BlobCreated"
BLOB_DELETED = "Microsoft.Storage.BlobDeleted"

# The index's vector size (stss_shared/data/doc_index_schema.json).
DEFAULT_VECTOR_DIMENSIONS = vector_dimensions()
# Whole document, one embedding (no chunking): text-embedding-3-small
# takes 8,191 tokens, about 4 characters each in English.
DEFAULT_MAX_CHARS = 24_000

_SUBJECT = re.compile(r"^/blobServices/default/containers/(?P<container>[^/]+)/blobs/(?P<blob>.+)$")
_GUID = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
# AI Search document keys: letters, digits, underscore, dash, equal sign.
_KEY = re.compile(r"^[A-Za-z0-9_\-=]{1,1024}$")


class RejectedDocument(ValueError):
    """A blob that must not be indexed (permanent: retrying cannot help)."""


class MalformedEvent(ValueError):
    """A queue message that is not one blob event (permanent: retrying cannot help)."""


class TransientError(RuntimeError):
    """A failure worth a retry (the queue message becomes visible again)."""


# --- Settings ---------------------------------------------------------------


@dataclass(frozen=True)
class IngestSettings:
    storage_docs_endpoint: str  # APIM /blob facade (or the account, locally)
    search_endpoint: str  # APIM /search facade (or the service, locally)
    search_index: str
    container: str = DOCS_CONTAINER
    vector_dimensions: int = DEFAULT_VECTOR_DIMENSIONS
    max_chars: int = DEFAULT_MAX_CHARS

    @classmethod
    def from_env(cls) -> IngestSettings:
        env = os.environ.get
        storage = env("STORAGE_DOCS_ENDPOINT", "").strip().rstrip("/")
        search = env("SEARCH_ENDPOINT", "").strip().rstrip("/")
        missing = [
            name
            for name, value in (("STORAGE_DOCS_ENDPOINT", storage), ("SEARCH_ENDPOINT", search))
            if not value
        ]
        if missing:
            raise RuntimeError(f"Not configured: {', '.join(missing)}")
        return cls(
            storage_docs_endpoint=storage,
            search_endpoint=search,
            search_index=env("SEARCH_INDEX_NAME", "").strip() or "hr-docs",
            container=env("DOCS_CONTAINER", "").strip() or DOCS_CONTAINER,
            vector_dimensions=int(env("VECTOR_DIMENSIONS", "") or DEFAULT_VECTOR_DIMENSIONS),
            max_chars=int(env("MAX_DOCUMENT_CHARS", "") or DEFAULT_MAX_CHARS),
        )


# --- Pure helpers -----------------------------------------------------------


def parse_subject(subject: str) -> tuple[str, str]:
    """(container, blob name) from a Blob Storage event subject.

    "/blobServices/default/containers/hr-docs/blobs/policies/pto-policy.md"
    -> ("hr-docs", "policies/pto-policy.md")
    """
    match = _SUBJECT.match(subject or "")
    if not match:
        raise RejectedDocument(f"Not a blob event subject: {subject!r}")
    return match["container"], match["blob"]


@dataclass(frozen=True)
class BlobEvent:
    id: str
    event_type: str
    subject: str


def parse_queue_message(body: bytes | str) -> BlobEvent:
    """One event, as Event Grid writes it to the queue.

    Event Grid schema (eventType) or CloudEvents (type). The host reads the
    message as is (host.json: messageEncoding "none"), so both plain JSON and
    base64-encoded JSON are accepted.
    """
    raw = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    raw = raw.strip()
    if not raw.startswith("{"):
        try:
            raw = base64.b64decode(raw, validate=True).decode("utf-8")
        except ValueError as exc:  # binascii.Error, UnicodeDecodeError
            raise MalformedEvent("Neither JSON nor base64-encoded JSON") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise MalformedEvent(f"Not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise MalformedEvent("Not one event (a JSON object)")
    event_type = data.get("eventType") or data.get("type")
    subject = data.get("subject")
    if not isinstance(event_type, str) or not isinstance(subject, str):
        raise MalformedEvent("No event type or subject")
    return BlobEvent(id=str(data.get("id") or "-"), event_type=event_type, subject=subject)


def parse_group_ids(raw: str | None) -> list[str]:
    """The blob's ACL: Entra group object IDs and/or "public". Fail closed.

    Group *names* are refused: tokens carry object IDs, so a name would match
    no user (an uploader resolves names to object IDs before it uploads).
    """
    groups = [g.strip() for g in (raw or "").split(",") if g.strip()]
    if not groups:
        raise RejectedDocument("No group_ids metadata (the document's ACL)")
    bad = [g for g in groups if g != PUBLIC_GROUP and not _GUID.match(g)]
    if bad:
        raise RejectedDocument(
            "group_ids must be Entra group object IDs or 'public', not: " + ", ".join(bad)
        )
    # Object IDs in tokens are lowercase; duplicates dropped after normalizing.
    return list(dict.fromkeys(g if g == PUBLIC_GROUP else g.lower() for g in groups))


def document_key(blob_name: str, document_id: str | None) -> str:
    """The index key: the metadata's document_id, else one derived from the blob name.

    Derived keys are URL-safe base64 of the name (AI Search keys allow letters,
    digits, "_", "-" and "="), so different names never collide.
    """
    if document_id:
        document_id = document_id.strip()
        if not _KEY.match(document_id):
            raise RejectedDocument(
                f"document_id {document_id!r}: only letters, digits, '_', '-' and '='"
            )
        return document_id
    key = base64.urlsafe_b64encode(blob_name.encode("utf-8")).decode("ascii")
    if len(key) > 1024:
        # Very long names: a stable hash instead (keys are at most 1,024 chars).
        key = "blob-" + hashlib.sha256(blob_name.encode("utf-8")).hexdigest()
    return key


def document_title(raw: str | None, blob_name: str) -> str:
    """The title metadata (percent-encoded), else the file name without extension."""
    if raw and raw.strip():
        return unquote(raw.strip())
    stem = blob_name.rsplit("/", 1)[-1]
    return stem.rsplit(".", 1)[0] if "." in stem else stem


def decode_text(content: bytes, max_chars: int) -> str:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise RejectedDocument("Not UTF-8 text (only text documents are ingested)") from exc
    if not text.strip():
        raise RejectedDocument("Empty document")
    if len(text) > max_chars:
        raise RejectedDocument(
            f"{len(text)} characters: more than {max_chars}, the most one embedding takes"
        )
    return text


def _odata_string(value: str) -> str:
    """An OData string literal: single quotes doubled."""
    return "'" + value.replace("'", "''") + "'"


def _raise_for_status(resp: httpx.Response, what: str) -> None:
    """429 and 5xx are transient (retry); any other error is a fault, also retried
    (after maxDequeueCount attempts the queue moves the message to its poison
    queue) but logged as such."""
    if resp.status_code < 400:
        return
    detail = f"{what}: HTTP {resp.status_code} {resp.text[:300]}"
    if resp.status_code == 429 or resp.status_code >= 500:
        raise TransientError(detail)
    raise RuntimeError(detail)


# --- Clients (through the APIM facades) -------------------------------------

TokenProvider = Callable[[str], Awaitable[str]]


async def _default_token(scope: str) -> str:
    from stss_shared.azure_auth import azure_token

    return await azure_token(scope)


@dataclass(frozen=True)
class Blob:
    name: str
    content: bytes
    metadata: dict[str, str]


class BlobReader:
    """Reads one blob, with its metadata, from the docs container."""

    def __init__(
        self,
        settings: IngestSettings,
        token: TokenProvider = _default_token,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._s = settings
        self._token = token
        self._transport = transport

    async def get(self, blob_name: str) -> Blob | None:
        """The blob, or None if it does not exist (deleted)."""
        url = f"{self._s.storage_docs_endpoint}/{self._s.container}/{quote(blob_name, safe='/')}"
        headers = {
            "Authorization": f"Bearer {await self._token(STORAGE_SCOPE)}",
            "x-ms-version": STORAGE_API_VERSION,
        }
        async with httpx.AsyncClient(timeout=60, transport=self._transport) as client:
            try:
                resp = await client.get(url, headers=headers)
            except httpx.HTTPError as exc:
                raise TransientError(f"Blob read: {exc}") from exc
        if resp.status_code == 404:
            return None
        _raise_for_status(resp, f"Blob read '{blob_name}'")
        metadata = {
            key[len("x-ms-meta-") :].lower(): value
            for key, value in resp.headers.items()
            if key.lower().startswith("x-ms-meta-")
        }
        return Blob(name=blob_name, content=resp.content, metadata=metadata)


class SearchIndex:
    """The documents index: upsert, find by source blob, delete."""

    def __init__(
        self,
        settings: IngestSettings,
        token: TokenProvider = _default_token,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._s = settings
        self._token = token
        self._transport = transport

    def _url(self, op: str) -> str:
        return (
            f"{self._s.search_endpoint}/indexes/{self._s.search_index}/docs/{op}"
            f"?api-version={SEARCH_API_VERSION}"
        )

    async def _post(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {await self._token(SEARCH_SCOPE)}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=60, transport=self._transport) as client:
            try:
                resp = await client.post(self._url(op), json=body, headers=headers)
            except httpx.HTTPError as exc:
                raise TransientError(f"Search {op}: {exc}") from exc
        _raise_for_status(resp, f"Search {op}")
        return resp.json()

    async def _index(self, actions: list[dict[str, Any]]) -> None:
        result = await self._post("index", {"value": actions})
        failed = [r for r in result.get("value", []) if not r.get("status", False)]
        # A delete of a key that is not there succeeds; anything else failing is real.
        if failed:
            first = failed[0]
            raise TransientError(
                f"Search rejected {len(failed)} action(s): "
                f"{first.get('key')}: {first.get('errorMessage', 'unknown')}"
            )

    async def ids_from_blob(self, blob_name: str) -> list[str]:
        result = await self._post(
            "search",
            {
                "search": "*",
                "filter": f"source_blob eq {_odata_string(blob_name)}",
                "select": "id",
                "top": 1000,
            },
        )
        return [doc["id"] for doc in result.get("value", [])]

    async def upsert(self, document: dict[str, Any]) -> None:
        await self._index([{"@search.action": "mergeOrUpload", **document}])

    async def delete(self, ids: list[str]) -> None:
        if ids:
            await self._index([{"@search.action": "delete", "id": i} for i in ids])


class Embedder(Protocol):
    async def embed(self, text: str) -> list[float]: ...


class BlobSource(Protocol):
    async def get(self, blob_name: str) -> Blob | None: ...


class DocumentIndex(Protocol):
    async def ids_from_blob(self, blob_name: str) -> list[str]: ...
    async def upsert(self, document: dict[str, Any]) -> None: ...
    async def delete(self, ids: list[str]) -> None: ...


# --- The handler ------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    action: str  # "indexed", "removed", "rejected", "ignored"
    blob: str
    document_id: str = ""
    removed: tuple[str, ...] = ()
    reason: str = ""


class DocIngestor:
    def __init__(
        self,
        settings: IngestSettings,
        blobs: BlobSource,
        index: DocumentIndex,
        llm: Embedder,
    ) -> None:
        self._s = settings
        self._blobs = blobs
        self._index = index
        self._llm = llm

    async def handle_event(self, event_type: str, subject: str) -> Outcome:
        """Make the index match the blob the event names (see the module docstring)."""
        try:
            container, blob_name = parse_subject(subject)
        except RejectedDocument as exc:
            return Outcome("ignored", subject, reason=str(exc))
        if container != self._s.container:
            return Outcome("ignored", blob_name, reason=f"container '{container}'")
        if event_type not in (BLOB_CREATED, BLOB_DELETED):
            return Outcome("ignored", blob_name, reason=f"event type '{event_type}'")
        return await self.sync_blob(blob_name)

    async def sync_blob(self, blob_name: str) -> Outcome:
        blob = await self._blobs.get(blob_name)
        if blob is None:
            removed = await self._remove(blob_name)
            return Outcome("removed", blob_name, removed=tuple(removed))
        try:
            document = await self._document(blob)
        except RejectedDocument as exc:
            # Fail closed: nothing from this blob stays searchable.
            removed = await self._remove(blob_name)
            return Outcome("rejected", blob_name, removed=tuple(removed), reason=str(exc))
        await self._index.upsert(document)
        # Same blob under an earlier document_id: remove the old document.
        stale = [i for i in await self._index.ids_from_blob(blob_name) if i != document["id"]]
        await self._index.delete(stale)
        return Outcome("indexed", blob_name, document_id=document["id"], removed=tuple(stale))

    async def _remove(self, blob_name: str) -> list[str]:
        ids = await self._index.ids_from_blob(blob_name)
        await self._index.delete(ids)
        return ids

    async def _document(self, blob: Blob) -> dict[str, Any]:
        group_ids = parse_group_ids(blob.metadata.get("group_ids"))
        key = document_key(blob.name, blob.metadata.get("document_id"))
        text = decode_text(blob.content, self._s.max_chars)
        vector = await self._llm.embed(text)  # raises on a kill or an APIM error: retried
        if len(vector) != self._s.vector_dimensions:
            raise RejectedDocument(
                f"Embedding has {len(vector)} dimensions, the index {self._s.vector_dimensions}: "
                "check AOAI_EMBEDDING_DEPLOYMENT"
            )
        return {
            "id": key,
            "title": document_title(blob.metadata.get("title"), blob.name),
            "content": text,
            "group_ids": group_ids,
            "contentVector": vector,
            "source_blob": blob.name,
        }


def default_ingestor() -> DocIngestor:
    """The Function's ingestor: its managed identity, through the APIM facades."""
    from stss_shared.aoai_client import AoaiClient

    settings = IngestSettings.from_env()
    return DocIngestor(
        settings,
        BlobReader(settings),
        SearchIndex(settings),
        AoaiClient(managed_identity=True),
    )
