"""The documents index: its definition, and creating it.

The one contract between the two document ingestion paths, which otherwise
know nothing of each other:
  backend/ingestion_local  operators: the repo's sample corpus
  backend/ingest_docs      the Azure Function: one blob event at a time

Both write documents that match data/doc_index_schema.json, and read its
vector size from here. Creating the index needs a Search role that may manage
indexes (Search Service Contributor, operators), so the Function never does:

  SEARCH_ENDPOINT=https://<search>.search.windows.net \\
    python -m stss_shared.doc_index hr-docs [NAME ...]

(`make doc-index DOC_INDEX=<name>`). Authenticates with SEARCH_API_KEY if
set, otherwise an Entra token (DefaultAzureCredential: your `az login`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from importlib import resources
from typing import Any

import httpx

SEARCH_API_VERSION = "2024-07-01"
SEARCH_SCOPE = "https://search.azure.com/.default"
SCHEMA_FILE = "doc_index_schema.json"
VECTOR_FIELD = "contentVector"

# Azure AI Search index names: lowercase letters, digits and dashes, starting
# and ending with a letter or digit, no "--", at most 128 characters.
_INDEX_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9]|-(?!-)){0,126}[a-z0-9]$|^[a-z0-9]$")


class IndexNameError(ValueError):
    """An index name Azure would reject."""


def _template() -> dict[str, Any]:
    text = resources.files("stss_shared").joinpath("data", SCHEMA_FILE).read_text("utf-8")
    return json.loads(text)


def index_schema(name: str) -> dict[str, Any]:
    """The definition of documents index `name`: a fresh copy of the template.

    Read again for every index, only the copy's "name" set, so each index has
    its own definition (same fields) and nothing is shared between copies.
    """
    schema = _template()
    schema["name"] = name
    return schema


def vector_dimensions() -> int:
    """Dimensions of the vector field (must match the embedding model)."""
    field = next(f for f in _template()["fields"] if f["name"] == VECTOR_FIELD)
    return int(field["dimensions"])


def index_name(name: str) -> str:
    """`name`, checked before any request (a typo touches no index)."""
    name = name.strip()
    if not _INDEX_NAME.match(name):
        raise IndexNameError(
            f"Invalid index name {name!r} "
            "(lowercase letters, digits and single dashes; at most 128 characters)"
        )
    return name


def search_headers() -> dict[str, str]:
    """Search management headers: SEARCH_API_KEY if set, otherwise an Entra token."""
    headers = {"Content-Type": "application/json"}
    key = os.environ.get("SEARCH_API_KEY", "").strip()
    if key:
        headers["api-key"] = key
    else:
        # The process-wide credential and its token cache (azure_auth).
        from .azure_auth import credential

        token = credential().get_token(SEARCH_SCOPE)
        headers["Authorization"] = f"Bearer {token.token}"
    return headers


async def create_index(
    endpoint: str,
    name: str,
    headers: dict[str, str],
    client: httpx.AsyncClient | None = None,
) -> int:
    """Create or update documents index `name`. Returns 201 (created) or 204 (updated)."""
    name = index_name(name)
    url = f"{endpoint.rstrip('/')}/indexes/{name}?api-version={SEARCH_API_VERSION}"
    own = client is None
    client = client or httpx.AsyncClient(timeout=30)
    try:
        resp = await client.put(url, json=index_schema(name), headers=headers)
    finally:
        if own:
            await client.aclose()
    if resp.status_code not in (201, 204):
        print(f"Index '{name}' returned {resp.status_code}: {resp.text}")
        resp.raise_for_status()
        raise RuntimeError(f"Index '{name}' returned {resp.status_code}")
    print(f"Index '{name}' {'created' if resp.status_code == 201 else 'updated'}.")
    return resp.status_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m stss_shared.doc_index",
        description="Create/update documents indexes, each from its own schema copy.",
    )
    parser.add_argument("names", nargs="+", metavar="NAME")
    args = parser.parse_args(argv)
    try:
        names = [index_name(n) for n in args.names]
    except IndexNameError as exc:
        parser.error(str(exc))
    endpoint = os.environ.get("SEARCH_ENDPOINT", "").strip()
    if not endpoint:
        parser.error("SEARCH_ENDPOINT is not set (the Search service, not the APIM facade)")

    async def run() -> None:
        headers = search_headers()
        for name in names:
            await create_index(endpoint, name, headers)

    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
