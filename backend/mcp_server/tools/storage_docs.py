"""`storage_docs` MCP tool — retrieves HR documents from Azure Blob Storage.

Documents are uploaded to blob storage by the ingestion pipeline, with
group_ids stored as blob metadata for ACL enforcement.

The caller's Entra group claims are used to filter documents — only
documents whose group_ids overlap with the caller's groups are returned.
"""

from __future__ import annotations

from typing import Any

from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient
from igm_shared.config import get_settings

SCHEMA: dict[str, Any] = {
    "name": "storage_docs",
    "description": "Retrieve HR documents from blob storage (access-controlled by group_ids metadata).",
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list_documents", "get_document"],
                "description": "Action to perform.",
            },
            "document_path": {
                "type": "string",
                "description": "Path of the document to retrieve (required for get_document).",
            },
        },
        "required": ["action"],
    },
}


def _is_authorized(blob_metadata: dict[str, str], caller_groups: list[str]) -> bool:
    """Check if the caller is authorized to access a document based on group_ids metadata."""
    group_ids_str = blob_metadata.get("group_ids", "")
    if not group_ids_str:
        return False
    doc_groups = [g.strip() for g in group_ids_str.split(",")]
    # Public documents are accessible to everyone
    if "public" in doc_groups:
        return True
    # Check overlap between caller groups and document groups
    return bool(set(caller_groups) & set(doc_groups))


async def run(arguments: dict[str, Any], caller_groups: list[str]) -> dict[str, Any]:
    s = get_settings()
    if not s.storage_docs_endpoint:
        return {"error": "STORAGE_DOCS_ENDPOINT not configured"}

    action = arguments.get("action", "")

    try:
        credential = DefaultAzureCredential()
        service = BlobServiceClient(account_url=s.storage_docs_endpoint, credential=credential)
        container = service.get_container_client("hr-docs")
    except Exception as exc:
        return {"error": f"Failed to connect to blob storage: {exc!s}"}

    if action == "list_documents":
        try:
            blobs = container.list_blobs(include=["metadata"])
            authorized_docs = []
            for blob in blobs:
                metadata = blob.metadata or {}
                if _is_authorized(metadata, caller_groups):
                    authorized_docs.append({
                        "name": blob.name,
                        "title": metadata.get("title", blob.name),
                        "document_id": metadata.get("document_id", ""),
                        "group_ids": metadata.get("group_ids", ""),
                    })
            return {"documents": authorized_docs}
        except Exception as exc:
            return {"error": f"Failed to list documents: {exc!s}"}

    if action == "get_document":
        document_path = arguments.get("document_path", "")
        if not document_path:
            return {"error": "document_path is required for get_document action"}

        try:
            blob = container.get_blob_client(document_path)
            properties = blob.get_blob_properties()
            metadata = properties.metadata or {}

            # ACL check
            if not _is_authorized(metadata, caller_groups):
                return {
                    "error": "Access denied: you do not have permission to access this document.",
                    "document_path": document_path,
                }

            # Download content
            stream = blob.download_blob()
            content = stream.readall().decode("utf-8")

            return {
                "document_path": document_path,
                "title": metadata.get("title", document_path),
                "document_id": metadata.get("document_id", ""),
                "content": content,
                "group_ids": metadata.get("group_ids", ""),
            }
        except Exception as exc:
            return {"error": f"Failed to retrieve document '{document_path}': {exc!s}"}

    return {"error": f"Unknown action: {action}"}