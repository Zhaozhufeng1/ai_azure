"""AI Search ingestion pipeline for the HR sample corpus.

Steps:
  1. Read the document manifest (path + ACL group names), and map each group
     name to its Entra group object ID (DOCUMENT_GROUP_IDS).
  2. Embed each document (whole document, no chunking; embeddings via APIM →
     AI Foundry, authenticated with an Entra token for the agents API that
     carries the Agent app role: yours via `az login` if you are listed in
     the Terraform `ingestion_user_ids`, or the GitHub deploy identity's).
  3. Create/update the documents index (SEARCH_INDEX_NAME) from its own copy of
     the doc_index_schema.json template.
  4. Upload documents with their security-trimming `group_ids`.
  5. Upload documents to Azure Blob Storage (for MCP server document retrieval).

Documents only: long-term memory (its index and its build) is the memory job,
backend/memory_job.

Usage:
  python ingest_local.py --create-index      # the documents index (SEARCH_INDEX_NAME)
  python ingest_local.py --doc-index NAME    # only the documents index NAME
  python ingest_local.py            # upload documents
  python ingest_local.py --all      # create index + upload documents + verify
  python ingest_local.py --verify   # read-only: check the index has documents

DOCUMENT_GROUP_IDS is a JSON map of manifest group name -> Entra group object
ID (`terraform output -raw document_group_ids`; `make ingest` sets it). Tokens
carry object IDs, so an unmapped name would match no user: ingestion stops
unless --allow-unmapped-groups.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))

from igm_shared.aoai_client import AoaiClient  # noqa: E402
from igm_shared.config import get_settings  # noqa: E402

HERE = Path(__file__).parent
API_VERSION = "2024-07-01"
MANIFEST = HERE / "sample_docs" / "manifest.json"
# ACL value for documents every signed-in user may read (not an Entra group).
PUBLIC_GROUP = "public"


class GroupMappingError(ValueError):
    """A manifest group name has no Entra group object ID."""


def document_group_ids() -> dict[str, str]:
    """DOCUMENT_GROUP_IDS: manifest group name -> Entra group object ID."""
    raw = os.environ.get("DOCUMENT_GROUP_IDS", "").strip()
    if not raw:
        return {}
    mapping = json.loads(raw)
    if not isinstance(mapping, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v for k, v in mapping.items()
    ):
        raise GroupMappingError("DOCUMENT_GROUP_IDS must be a JSON object of name -> object ID")
    return mapping


def resolve_group_ids(
    names: list[str], mapping: dict[str, str], allow_unmapped: bool = False
) -> list[str]:
    """Map manifest group names to object IDs (`public` stays as is)."""
    resolved: list[str] = []
    for name in names:
        if name == PUBLIC_GROUP:
            resolved.append(name)
        elif name in mapping:
            resolved.append(mapping[name])
        elif allow_unmapped:
            resolved.append(name)
        else:
            raise GroupMappingError(
                f"group '{name}' is not in DOCUMENT_GROUP_IDS (terraform output document_group_ids)"
            )
    return resolved


def load_manifest(allow_unmapped_groups: bool = False) -> list[dict]:
    """The manifest with each entry's group_ids resolved to object IDs.

    Exits non-zero if the manifest is missing or a group cannot be resolved.
    """
    if not MANIFEST.exists():
        print(f"Error: Manifest not found at {MANIFEST}")
        sys.exit(1)
    manifest = json.loads(MANIFEST.read_text())
    try:
        mapping = document_group_ids()
        for entry in manifest:
            entry["group_ids"] = resolve_group_ids(
                entry["group_ids"], mapping, allow_unmapped=allow_unmapped_groups
            )
    except (GroupMappingError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}. Use --allow-unmapped-groups to upload group names as is.")
        sys.exit(1)
    return manifest


def _vector_dimensions() -> int:
    """Dimensions of `contentVector` in doc_index_schema.json (must match the embedding model)."""
    schema = json.loads((HERE / "doc_index_schema.json").read_text())
    field = next(f for f in schema["fields"] if f["name"] == "contentVector")
    return int(field["dimensions"])


def _headers() -> dict[str, str]:
    """Search auth headers: API key if configured, otherwise an Entra token."""
    s = get_settings()
    headers = {"Content-Type": "application/json"}
    if s.search_api_key:
        headers["api-key"] = s.search_api_key
    else:
        from azure.identity import DefaultAzureCredential

        token = DefaultAzureCredential().get_token("https://search.azure.com/.default")
        headers["Authorization"] = f"Bearer {token.token}"
    return headers


DOC_SCHEMA = "doc_index_schema.json"

# Azure AI Search index names: lowercase letters, digits and dashes, starting
# and ending with a letter or digit, no "--", at most 128 characters.
_INDEX_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9]|-(?!-)){0,126}[a-z0-9]$|^[a-z0-9]$")


class IndexNameError(ValueError):
    """An index name Azure would reject."""


def index_schema(name: str) -> dict:
    """The definition of documents index `name`: a fresh copy of the template.

    doc_index_schema.json is a template: read again for every index, only the
    copy's "name" set, so each index has its own definition (same fields).
    """
    schema_path = HERE / DOC_SCHEMA
    if not schema_path.exists():
        print(f"Error: Schema file not found at {schema_path}")
        sys.exit(1)
    schema = json.loads(schema_path.read_text())
    schema["name"] = name
    return schema


def doc_index_name(name: str) -> str:
    """`name`, checked before any request (a typo touches no index)."""
    name = name.strip()
    if not _INDEX_NAME.match(name):
        raise IndexNameError(
            f"Invalid index name {name!r} "
            "(lowercase letters, digits and single dashes; at most 128 characters)"
        )
    return name


async def create_index(name: str | None = None) -> None:
    """Create or update the documents index `name` (default SEARCH_INDEX_NAME)."""
    s = get_settings()
    name = doc_index_name(name or s.search_index)
    url = f"{s.search_endpoint}/indexes/{name}?api-version={API_VERSION}"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.put(url, json=index_schema(name), headers=_headers())
        if resp.status_code == 201:
            print(f"Index '{name}' created.")
        elif resp.status_code == 204:
            print(f"Index '{name}' updated.")
        else:
            print(f"Index operation returned {resp.status_code}: {resp.text}")
            resp.raise_for_status()


async def upload_to_blob_storage(allow_unmapped_groups: bool = False) -> None:
    """Upload sample documents to Azure Blob Storage for MCP server access.

    The MCP server reads documents from blob storage for the document
    retrieval tool. Each document is uploaded with its group_ids as metadata
    for ACL enforcement.
    """
    s = get_settings()
    if not s.storage_docs_endpoint:
        print("  Skipping blob upload: STORAGE_DOCS_ENDPOINT not configured.")
        return

    manifest = load_manifest(allow_unmapped_groups)

    # Use managed identity via DefaultAzureCredential
    from azure.identity import DefaultAzureCredential
    from azure.storage.blob import BlobServiceClient

    credential = DefaultAzureCredential()
    service = BlobServiceClient(account_url=s.storage_docs_endpoint, credential=credential)
    container = service.get_container_client("hr-docs")

    # Ensure container exists
    try:
        container.create_container()
    except Exception:
        pass  # Container may already exist

    for i, entry in enumerate(manifest):
        doc_path = HERE / "sample_docs" / entry["path"]
        if not doc_path.exists():
            print(f"  Warning: Document not found: {doc_path}, skipping.")
            continue

        blob_name = entry["path"]
        content = doc_path.read_bytes()

        # Set metadata for ACL enforcement. Metadata travels as HTTP headers
        # (ASCII only), so the title is percent-encoded; storage_docs decodes it.
        metadata = {
            "document_id": entry["id"],
            "title": quote(entry["title"]),
            "group_ids": ",".join(entry["group_ids"]),
        }

        blob = container.get_blob_client(blob_name)
        blob.upload_blob(content, overwrite=True, metadata=metadata)
        print(f"  [{i + 1}/{len(manifest)}] Uploaded '{blob_name}' to blob storage.")

    print(f"  Done. {len(manifest)} documents uploaded to blob storage.")


async def _get_apim_token() -> str:
    """Get a token for the agents API (APIM /openai) with DefaultAzureCredential.

    Locally this is your `az login` user token (the Azure CLI is pre-authorized
    for the agents API). APIM's /openai policy admits it only with the Agent app
    role, which Terraform assigns to `ingestion_user_ids` (sign in again after
    the assignment so the token carries it); in CI, the deploy identity's.
    DefaultAzureCredential is synchronous, so it runs in a worker thread.
    """
    from azure.identity import DefaultAzureCredential

    s = get_settings()
    credential = DefaultAzureCredential()
    token = await asyncio.to_thread(credential.get_token, s.api_audience + "/.default")
    return token.token


async def upload_documents(
    allow_missing_embeddings: bool = False, allow_unmapped_groups: bool = False
) -> None:
    """Upload documents from the manifest to AI Search with embeddings.

    Exits non-zero if any document could not be embedded (or its vector does
    not match the index's dimensions), unless `allow_missing_embeddings`.
    """
    s = get_settings()
    manifest = load_manifest(allow_unmapped_groups)
    # Get a token for APIM calls (managed identity in Azure, or fallback)
    try:
        token = await _get_apim_token()
    except Exception as exc:
        token = ""
        print(f"  Warning: could not get a token for APIM ({exc}); embeddings will fail.")
    llm = AoaiClient(bearer_token=token)
    dimensions = _vector_dimensions()
    missing: list[str] = []

    docs = []
    for i, entry in enumerate(manifest):
        doc_path = HERE / "sample_docs" / entry["path"]
        if not doc_path.exists():
            print(f"  Warning: Document not found: {doc_path}, skipping.")
            continue

        content = doc_path.read_text()
        print(f"  [{i + 1}/{len(manifest)}] Processing '{entry['id']}' ({len(content)} chars)...")

        # Generate embedding for vector search
        try:
            vector = await llm.embed(content)
            print(f"    Embedding generated ({len(vector)} dimensions).")
        except Exception as exc:
            print(f"    Embedding failed: {exc}")
            vector = None
        if vector is not None and len(vector) != dimensions:
            print(
                f"    Embedding has {len(vector)} dimensions but the index expects {dimensions}: "
                f"check AOAI_EMBEDDING_DEPLOYMENT and doc_index_schema.json."
            )
            vector = None
        if vector is None:
            missing.append(entry["id"])

        doc = {
            "@search.action": "mergeOrUpload",
            "id": entry["id"],
            "title": entry["title"],
            "content": content,
            "group_ids": entry["group_ids"],
            # The blob it is uploaded as (upload_to_blob_storage): the event-driven
            # ingestion (backend/ingest_docs) finds the document by it when the
            # blob is deleted.
            "source_blob": entry["path"],
        }
        if vector:
            doc["contentVector"] = vector
        docs.append(doc)

    if not docs:
        print("No documents to upload.")
        return

    # Upload in batches of 100 (AI Search limit)
    batch_size = 100
    for i in range(0, len(docs), batch_size):
        batch = docs[i : i + batch_size]
        url = f"{s.search_endpoint}/indexes/{s.search_index}/docs/index?api-version={API_VERSION}"
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(url, json={"value": batch}, headers=_headers())
            if resp.status_code != 200:
                print(f"  Upload error: {resp.status_code} - {resp.text}")
                resp.raise_for_status()
            result = resp.json()
            indexed = sum(1 for r in result.get("value", []) if r.get("status", False))
            errors = [r for r in result.get("value", []) if r.get("statusCode", 200) >= 400]
            print(f"  Uploaded batch: {indexed} indexed, {len(errors)} errors.")
            if errors:
                for err in errors[:3]:
                    print(f"    Error: {err.get('errorMessage', 'unknown')}")

    print(f"Done. {len(docs)} documents uploaded to '{s.search_index}'.")
    if missing:
        print(f"  {len(missing)} of {len(docs)} documents have no embedding: {', '.join(missing)}")
        if not allow_missing_embeddings:
            print("  Failing (vector search needs them); use --allow-missing-embeddings to accept.")
            sys.exit(1)


async def verify_index() -> bool:
    """Verify the index exists and has documents. Returns True on success."""
    s = get_settings()
    if not s.search_endpoint:
        print("Index check failed: SEARCH_ENDPOINT not configured.")
        return False
    url = f"{s.search_endpoint}/indexes/{s.search_index}/docs/$count?api-version={API_VERSION}"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(url, headers=_headers())
    if resp.status_code != 200:
        print(f"Index check failed: {resp.status_code} - {resp.text}")
        return False
    count = int(resp.text.lstrip("\ufeff"))
    print(f"Index '{s.search_index}' has {count} documents.")
    return count > 0


async def main() -> None:
    parser = argparse.ArgumentParser(description="HR AI Search ingestion")
    parser.add_argument(
        "--create-index",
        action="store_true",
        help="Create/update the documents index (SEARCH_INDEX_NAME).",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Create index + upload documents + blob storage.",
    )
    parser.add_argument(
        "--doc-index",
        metavar="NAME",
        default=None,
        help="Create/update only the documents index NAME (from its own schema copy), then exit.",
    )
    parser.add_argument("--verify", action="store_true", help="Verify index status.")
    parser.add_argument("--skip-blob", action="store_true", help="Skip blob storage upload.")
    parser.add_argument(
        "--allow-missing-embeddings",
        action="store_true",
        help="Upload documents even if embeddings fail (keyword search only).",
    )
    parser.add_argument(
        "--allow-unmapped-groups",
        action="store_true",
        help="Upload manifest group names that DOCUMENT_GROUP_IDS does not map (local dev).",
    )
    args = parser.parse_args()

    # Only the named documents index, then exit (nothing uploaded).
    if args.doc_index is not None:
        if args.all or args.create_index:
            parser.error("--doc-index creates only the named index: not with --all/--create-index")
        try:
            name = doc_index_name(args.doc_index)
        except IndexNameError as exc:
            parser.error(str(exc))
        await create_index(name)
        return

    if args.all or args.create_index:
        print("Creating/updating index...")
        await create_index()

    # --verify on its own is read-only; plain `ingest_local.py` uploads documents.
    if args.all or not (args.create_index or args.verify):
        print("Uploading documents to AI Search...")
        await upload_documents(
            allow_missing_embeddings=args.allow_missing_embeddings,
            allow_unmapped_groups=args.allow_unmapped_groups,
        )

        if not args.skip_blob:
            print("Uploading documents to blob storage...")
            await upload_to_blob_storage(allow_unmapped_groups=args.allow_unmapped_groups)

    if args.verify or args.all:
        print("Verifying index...")
        if not await verify_index():
            sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
