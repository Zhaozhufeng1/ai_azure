"""Entra access tokens for the app's own identity.

DefaultAzureCredential: the app's user-assigned managed identity in Container
Apps (AZURE_CLIENT_ID), your `az login` locally. No keys: Azure checks the
identity's role assignments on each call.
"""

from __future__ import annotations

import asyncio
from typing import Any

_credential: Any = None


async def azure_token(scope: str) -> str:
    """Access token for `scope` (e.g. "https://search.azure.com/.default")."""
    global _credential
    if _credential is None:
        # Sync credential (the aio variant needs aiohttp); reused for its token cache.
        from azure.identity import DefaultAzureCredential

        _credential = DefaultAzureCredential()
    token = await asyncio.to_thread(_credential.get_token, scope)
    return token.token
