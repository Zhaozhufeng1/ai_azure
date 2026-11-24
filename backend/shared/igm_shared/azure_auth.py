"""Entra access tokens for the app's own identity: one credential per process.

DefaultAzureCredential: the app's user-assigned managed identity in Container
Apps (AZURE_CLIENT_ID), your `az login` locally. No keys: Azure checks the
identity's role assignments on each call.

Every module that needs a token for the app's own identity uses this one
credential (azure_token, credential, async_credential) instead of creating
its own. A credential caches the tokens it gets, per scope, until shortly
before they expire, so one shared instance means one token request per scope
per hour for the whole process, however many requests and modules use it. A
credential per module (or worse, per call) multiplies the requests to the
managed identity endpoint and to Entra, which throttles them at scale.

The OBO exchange (obo.py) is separate: it authenticates as the agents app with
the managed identity's federated credential, and caches per user.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

_credential: Any = None
_lock = threading.Lock()


def credential() -> Any:
    """The process-wide DefaultAzureCredential (sync), created on first use."""
    global _credential
    if _credential is None:
        with _lock:
            if _credential is None:
                # Sync credential (the aio variant needs aiohttp); its token
                # cache is what every caller shares.
                from azure.identity import DefaultAzureCredential

                _credential = DefaultAzureCredential()
    return _credential


async def azure_token(scope: str) -> str:
    """Access token for `scope` (e.g. "https://search.azure.com/.default")."""
    token = await asyncio.to_thread(credential().get_token, scope)
    return token.token


class AsyncCredential:
    """Async view of the shared credential, for Azure SDK aio clients.

    The aio clients (Service Bus, AI Agents) await credential.get_token(). The
    aio identity credential needs aiohttp and would keep a cache of its own;
    this runs the shared sync credential in a worker thread instead. Closing
    it does not close the shared credential: clients come and go, the token
    cache stays.
    """

    async def get_token(self, *scopes: str, **kwargs: Any) -> Any:
        return await asyncio.to_thread(credential().get_token, *scopes, **kwargs)

    async def close(self) -> None:
        return None

    async def __aenter__(self) -> AsyncCredential:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()


def async_credential() -> AsyncCredential:
    return AsyncCredential()


def reset() -> None:
    """Forget the shared credential (tests)."""
    global _credential
    with _lock:
        _credential = None
