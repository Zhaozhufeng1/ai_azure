"""`storage_docs` MCP tool — retrieves HR documents from Azure Blob Storage.

Documents are uploaded to blob storage by the ingestion pipeline, with
group_ids stored as blob metadata for ACL enforcement.

The caller's Entra group claims are used to filter documents — only
documents whose group_ids overlap with the caller's groups are returned.

Calls Blob Storage through APIM /blob (STORAGE_DOCS_ENDPOINT, set by Terraform
to the facade) with the MCP managed identity's token (no key). Terraform gives
that identity "Storage Blob Data Reader" on the docs container only.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import quote, unquote

import httpx
from stss_shared import azure_auth
from stss_shared.config import get_settings

STORAGE_SCOPE = "https://storage.azure.com/.default"
CONTAINER = "hr-docs"
# Entra (OAuth) requests to Blob Storage need x-ms-version 2017-11-09 or later.
STORAGE_API_VERSION = "2023-11-03"

SCHEMA: dict[str, Any] = {
    "name": "storage_docs",
    "description": (
        "Retrieve HR documents from blob storage (access-controlled by group_ids metadata)."
    ),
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


def _is_authorized(metadata: dict[str, str], caller_groups: list[str]) -> bool:
    """Check if the caller is authorized to access a document based on group_ids metadata."""
    group_ids_str = metadata.get("group_ids", "")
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

    if action not in ("list_documents", "get_document"):
        return {"error": f"Unknown action: {action}"}

    container_url = f"{s.storage_docs_endpoint.rstrip('/')}/{CONTAINER}"
    headers = {
        "Authorization": f"Bearer {await azure_auth.azure_token(STORAGE_SCOPE)}",
        "x-ms-version": STORAGE_API_VERSION,
    }

    async with httpx.AsyncClient(timeout=30) as client:
        if action == "list_documents":
            # include=metadata: the ACL check needs each blob's group_ids.
            url = f"{container_url}?restype=container&comp=list&include=metadata"
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            root = ET.fromstring(resp.text)
            blobs = []
            for blob_elem in root.findall(".//Blob"):
                name = blob_elem.find("Name")
                metadata_elem = blob_elem.find("Metadata")
                metadata = {}
                if metadata_elem is not None:
                    for prop in metadata_elem:
                        metadata[prop.tag] = prop.text or ""
                if _is_authorized(metadata, caller_groups):
                    blobs.append(
                        {
                            "name": name.text if name is not None else "",
                            "title": unquote(
                                metadata.get("title", name.text if name is not None else "")
                            ),
                            "document_id": metadata.get("document_id", ""),
                            "group_ids": metadata.get("group_ids", ""),
                        }
                    )
            return {"documents": blobs}

        if action == "get_document":
            document_path = arguments.get("document_path", "")
            if not document_path:
                return {"error": "document_path is required for get_document action"}

            # Get blob properties (metadata) via HEAD
            head_url = f"{container_url}/{quote(document_path)}"
            head_resp = await client.head(head_url, headers=headers)
            if head_resp.status_code == 404:
                return {"error": f"Document '{document_path}' not found."}
            # A 403 (role missing) must surface as an error, not as "no ACL".
            head_resp.raise_for_status()

            # Parse metadata from response headers
            metadata = {}
            for key, value in head_resp.headers.items():
                if key.startswith("x-ms-meta-"):
                    metadata[key[10:]] = value

            # ACL check
            if not _is_authorized(metadata, caller_groups):
                return {
                    "error": "Access denied: you do not have permission to access this document.",
                    "document_path": document_path,
                }

            # Download content via GET
            get_resp = await client.get(head_url, headers=headers)
            get_resp.raise_for_status()
            content = get_resp.text

            return {
                "document_path": document_path,
                "title": unquote(metadata.get("title", document_path)),
                "document_id": metadata.get("document_id", ""),
                "content": content,
                "group_ids": metadata.get("group_ids", ""),
            }

    return {"error": f"Unknown action: {action}"}
