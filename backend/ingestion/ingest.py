"""AI Search ingestion pipeline for the HR sample corpus.

Steps:
  1. Read the document manifest (path + ACL group_ids).
  2. Chunk + embed each document (embeddings via APIM → AI Foundry).
  3. Create/update the index from index_schema.json.
  4. Upload documents with their security-trimming `group_ids`.
  5. Upload documents to Azure Blob Storage (for MCP server document retrieval).

Usage:
  python ingest.py --create-index
  python ingest.py            # upload documents
  python ingest.py --all      # create index + upload documents
  python ingest.py --verify   # read-only: check the index has documents
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))

from igm_shared.aoai_client import AoaiClient  # noqa: E402
from igm_shared.config import get_settings  # noqa: E402

HERE = Path(__file__).parent
API_VERSION = "2024-07-01"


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


async def create_index() -> None:
    """Create or update the AI Search index from the schema file."""
    s = get_settings()
    schema_path = HERE / "index_schema.json"
    if not schema_path.exists():
        print(f"Error: Schema file not found at {schema_path}")
        sys.exit(1)

    schema = json.loads(schema_path.read_text())
    # Update the index name from settings
    schema["name"] = s.search_index

    url = f"{s.search_endpoint}/indexes/{s.search_index}?api-version={API_VERSION}"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.put(url, json=schema, headers=_headers())
        if resp.status_code == 201:
            print(f"Index '{s.search_index}' created.")
        elif resp.status_code == 204:
            print(f"Index '{s.search_index}' updated.")
        else:
            print(f"Index operation returned {resp.status_code}: {resp.text}")
            resp.raise_for_status()


async def upload_to_blob_storage() -> None:
    """Upload sample documents to Azure Blob Storage for MCP server access.

    The MCP server reads documents from blob storage for the document
    retrieval tool. Each document is uploaded with its group_ids as metadata
    for ACL enforcement.
    """
    s = get_settings()
    if not s.storage_docs_endpoint:
        print("  Skipping blob upload: STORAGE_DOCS_ENDPOINT not configured.")
        return

    manifest_path = HERE / "sample_docs" / "manifest.json"
    if not manifest_path.exists():
        print(f"  Error: Manifest not found at {manifest_path}")
        return

    manifest = json.loads(manifest_path.read_text())
    f"{s.storage_docs_endpoint.rstrip('/')}/hr-docs"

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

        # Set metadata for ACL enforcement
        metadata = {
            "document_id": entry["id"],
            "title": entry["title"],
            "group_ids": ",".join(entry["group_ids"]),
        }

        blob = container.get_blob_client(blob_name)
        blob.upload_blob(content, overwrite=True, metadata=metadata)
        print(f"  [{i + 1}/{len(manifest)}] Uploaded '{blob_name}' to blob storage.")

    print(f"  Done. {len(manifest)} documents uploaded to blob storage.")


async def _get_apim_token() -> str:
    """Get an access token for APIM calls using managed identity."""
    from azure.identity import DefaultAzureCredential

    s = get_settings()
    credential = DefaultAzureCredential()
    scope = s.api_audience + "/.default"
    token = await credential.get_token(scope)
    return token.token


async def upload_documents() -> None:
    """Upload documents from the manifest to AI Search with embeddings."""
    s = get_settings()
    manifest_path = HERE / "sample_docs" / "manifest.json"
    if not manifest_path.exists():
        print(f"Error: Manifest not found at {manifest_path}")
        sys.exit(1)

    manifest = json.loads(manifest_path.read_text())
    # Get a token for APIM calls (managed identity in Azure, or fallback)
    try:
        token = await _get_apim_token()
    except Exception:
        token = ""
        print("  Warning: Could not acquire APIM token. Embeddings may fail without APIM auth.")
    llm = AoaiClient(bearer_token=token)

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
            print(f"    Embedding skipped: {exc}")
            vector = None

        doc = {
            "@search.action": "mergeOrUpload",
            "id": entry["id"],
            "title": entry["title"],
            "content": content,
            "group_ids": entry["group_ids"],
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
    parser.add_argument("--create-index", action="store_true", help="Create/update the index.")
    parser.add_argument(
        "--all",
        action="store_true",
        help="Create index + upload documents + blob storage.",
    )
    parser.add_argument("--verify", action="store_true", help="Verify index status.")
    parser.add_argument("--skip-blob", action="store_true", help="Skip blob storage upload.")
    args = parser.parse_args()

    if args.all or args.create_index:
        print("Creating/updating index...")
        await create_index()

    # --verify on its own is read-only; plain `ingest.py` uploads documents.
    if args.all or not (args.create_index or args.verify):
        print("Uploading documents to AI Search...")
        await upload_documents()

        if not args.skip_blob:
            print("Uploading documents to blob storage...")
            await upload_to_blob_storage()

    if args.verify or args.all:
        print("Verifying index...")
        if not await verify_index():
            sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
