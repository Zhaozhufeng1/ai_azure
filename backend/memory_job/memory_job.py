"""Long-term memory job (plan phase 3): build users' memory, or create its index.

A scheduled Container Apps job (infra/modules/container_apps, `caj-<prefix>-
memory-builder`) runs `build` once a day with its own managed identity:

  build      one run of memory_builder.build_memories(): conversations that
             turned long-term (10-90 days old) of users who opted in become
             memory items in MEMORY_INDEX_NAME; items whose conversation is
             gone or past retention are deleted. Idempotent. Exit 0, or 1 if
             any conversation failed or the run could not start.

Operators (never the job) create or update memory indexes:

  create-index NAME [NAME ...]
             each index from its own copy of memory_index_schema.json (only
             its "name" set). Needs a Search role that may manage indexes
             (Search Service Contributor), which the job identity does not
             have: its role covers documents in one index only.

MEMORY_INDEX_NAME has no default: `build` stops without it. Document ingestion
(backend/ingestion_local) is separate and never touches memory indexes.

Usage:
  python memory_job.py build
  SEARCH_ENDPOINT=https://<search>.search.windows.net \\
    python memory_job.py create-index user-lt-memory
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

import httpx

HERE = Path(__file__).resolve().parent
SCHEMA = HERE / "memory_index_schema.json"
API_VERSION = "2024-07-01"
SEARCH_SCOPE = "https://search.azure.com/.default"
SERVICE_NAME = "memory-builder"

logger = logging.getLogger("memory_job")

# Azure AI Search index names: lowercase letters, digits and dashes, starting
# and ending with a letter or digit, no "--", at most 128 characters.
_INDEX_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9]|-(?!-)){0,126}[a-z0-9]$|^[a-z0-9]$")


class IndexNameError(ValueError):
    """An index name missing, invalid for Azure, or the documents index."""


def index_names(names: list[str] | None) -> list[str]:
    """The memory indexes to create: exactly `names` (no default).

    Duplicates dropped (order kept). Every name is checked before any request,
    so a typo fails without touching an index. The documents index
    (SEARCH_INDEX_NAME, default hr-docs) is refused: its schema would be
    replaced.
    """
    chosen = list(dict.fromkeys(n.strip() for n in names or []))
    if not chosen:
        raise IndexNameError("No memory index name given (there is no default)")
    bad = [n for n in chosen if not _INDEX_NAME.match(n)]
    if bad:
        raise IndexNameError(
            "Invalid index name(s): "
            + ", ".join(repr(n) for n in bad)
            + " (lowercase letters, digits and single dashes; at most 128 characters)"
        )
    docs = os.environ.get("SEARCH_INDEX_NAME", "").strip() or "hr-docs"
    if docs in chosen:
        raise IndexNameError(f"'{docs}' is the documents index (SEARCH_INDEX_NAME)")
    return chosen


def index_schema(name: str) -> dict[str, Any]:
    """The definition of memory index `name`: a fresh copy of the template.

    The template is read again for every index and only the copy's "name" is
    set, so each index has its own definition (same fields), nothing shared.
    """
    schema = json.loads(SCHEMA.read_text())
    schema["name"] = name
    return schema


async def _headers() -> dict[str, str]:
    key = os.environ.get("SEARCH_API_KEY", "")
    if key:
        return {"api-key": key, "Content-Type": "application/json"}
    from stss_shared.azure_auth import azure_token

    return {
        "Authorization": f"Bearer {await azure_token(SEARCH_SCOPE)}",
        "Content-Type": "application/json",
    }


async def put_index(endpoint: str, name: str) -> str:
    """PUT one memory index. Returns "created" or "updated"; raises otherwise."""
    url = f"{endpoint.rstrip('/')}/indexes/{name}?api-version={API_VERSION}"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.put(url, json=index_schema(name), headers=await _headers())
    if resp.status_code == 201:
        return "created"
    if resp.status_code == 204:
        return "updated"
    raise RuntimeError(f"{resp.status_code}: {resp.text[:300]}")


async def create_indexes(endpoint: str, names: list[str]) -> list[str]:
    """Create or update each index; each is tried even if an earlier one
    fails. Returns the names that failed."""
    failed: list[str] = []
    for name in names:
        try:
            print(f"Index '{name}' {await put_index(endpoint, name)}.")
        except Exception as exc:  # noqa: BLE001
            print(f"Index '{name}' not created/updated: {exc}")
            failed.append(name)
    return failed


async def build() -> int:
    """One memory build. Exit code: 0 done, 1 not started or a conversation failed."""
    from stss_shared import memory_builder
    from stss_shared.config import get_settings

    s = get_settings()
    if not s.memory_index_name:
        logger.error("MEMORY_INDEX_NAME is not set (no default): nothing built")
        return 1
    if not s.search_endpoint:
        logger.error("SEARCH_ENDPOINT is not set: nothing built")
        return 1
    stats = await memory_builder.build_memories()
    logger.info("Memory build: %s", stats)
    if stats.get("aborted"):
        return 1
    return 1 if stats["failed"] else 0


def _setup_telemetry() -> None:
    from stss_shared.telemetry import setup_telemetry

    setup_telemetry(SERVICE_NAME, os.environ.get("APP_INSIGHTS_CONNECTION_STRING") or None)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Long-term memory job")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("build", help="Build users' long-term memory once (the scheduled job).")
    create = sub.add_parser(
        "create-index",
        help="Create/update memory indexes (operators), each from its own schema copy.",
    )
    create.add_argument("names", nargs="+", metavar="NAME")
    args = parser.parse_args(argv)

    if args.command == "create-index":
        try:
            names = index_names(args.names)
        except IndexNameError as exc:
            parser.error(str(exc))
        endpoint = os.environ.get("SEARCH_ENDPOINT", "").strip()
        if not endpoint:
            parser.error("SEARCH_ENDPOINT is not set (the Search service, not the APIM facade)")
        failed = asyncio.run(create_indexes(endpoint, names))
        if failed:
            print(f"Failed: {', '.join(failed)}")
            return 1
        return 0

    # Default (no command): the scheduled build.
    _setup_telemetry()
    return asyncio.run(build())


if __name__ == "__main__":
    sys.exit(main())
