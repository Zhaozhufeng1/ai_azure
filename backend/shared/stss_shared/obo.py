"""OBO (On-Behalf-Of) token exchange client.

Exchanges a user's access token for a token targeting a downstream API, so the
downstream service sees the user's identity in a token scoped only to itself.

The only OBO target is the MCP server: the user token (audience
api://stss-pilot-agents) is exchanged for an MCP-only token (api://stss-pilot-mcp).
The supervisor does this before publishing a bus task, so messages carry the
MCP token rather than the user's agents token (message_bus.fan_out). The
specialists have no HTTP task endpoint and never exchange: they call MCP with
the sealed token from the message.

Client authentication for the exchange:
  - Azure: the agent's managed identity signs in as the agents app registration
    through a federated identity credential (no secrets).
  - Local dev with a service principal: AZURE_CLIENT_SECRET.
  - Local dev without a tenant: no exchange; callers forward the user token.

In Azure a failed exchange raises OboError. It never falls back to forwarding
the user's original token.

At scale (many users, many concurrent tasks), the exchange is what reaches
Entra's token endpoint, which throttles. So:
  - exchanged tokens are cached per (user token, scope) until a minute before
    they expire; the cache keeps the most recently used entries (LRU), so a
    full cache drops the oldest users, never everyone at once
  - concurrent requests for the same user token and scope share one exchange
  - a throttled (429) or temporarily failing (5xx, network) exchange is retried
    a few times, after the Retry-After Entra sends, else a short backoff
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import OrderedDict
from typing import Any

import httpx

from .config import get_settings

# Audience Entra expects on a managed identity token used as a client assertion.
_FIC_SCOPE = "api://AzureADTokenExchange/.default"
# Refresh exchanged tokens this many seconds before they expire.
_EXPIRY_SKEW = 60
# One entry per active user (and scope): about 3 KB each.
_MAX_CACHE_ENTRIES = 10_000
# Retries of a throttled or failing exchange, and the longest wait honored.
_RETRIES = 3
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_MAX_RETRY_WAIT = 10.0

# (sha256(user_token), scope) -> (access_token, expires_at), least recently used first.
_token_cache: OrderedDict[tuple[str, str], tuple[str, float]] = OrderedDict()
# Exchanges in progress, so concurrent callers for the same key wait for one.
_inflight: dict[tuple[str, str], asyncio.Task[str]] = {}


class OboError(Exception):
    """Raised when an OBO exchange is required but cannot be completed."""


_mi_credential: Any = None


async def _client_assertion() -> str:
    """Managed identity token that proves the agents app's identity to Entra."""
    global _mi_credential
    if _mi_credential is None:
        # Sync credential (the aio variant needs aiohttp); reused for its token cache.
        from azure.identity import ManagedIdentityCredential

        _mi_credential = ManagedIdentityCredential(client_id=get_settings().client_id or None)
    token = await asyncio.to_thread(_mi_credential.get_token, _FIC_SCOPE)
    return token.token


def _cache_get(key: tuple[str, str]) -> str | None:
    cached = _token_cache.get(key)
    if cached is None:
        return None
    if cached[1] <= time.time():
        del _token_cache[key]
        return None
    _token_cache.move_to_end(key)
    return cached[0]


def _cache_put(key: tuple[str, str], token: str, expires_in: int) -> None:
    _token_cache[key] = (token, time.time() + expires_in - _EXPIRY_SKEW)
    _token_cache.move_to_end(key)
    while len(_token_cache) > _MAX_CACHE_ENTRIES:
        _token_cache.popitem(last=False)


def _retry_wait(resp: Any, attempt: int) -> float:
    """Seconds to wait before retry `attempt` (1-based): Retry-After, else backoff."""
    try:
        after = float(resp.headers.get("Retry-After", ""))
    except (AttributeError, TypeError, ValueError):
        after = 0.5 * 2 ** (attempt - 1)
    return max(0.0, min(after, _MAX_RETRY_WAIT))


async def exchange_token(user_token: str, target_scope: str) -> str | None:
    """Exchange a user token for a token targeting `target_scope`.

    Returns None only in local dev without a tenant (callers then forward the
    user token). Raises OboError if the exchange is configured but fails.
    """
    s = get_settings()
    if not s.tenant_id:
        return None
    if not s.agents_app_client_id:
        raise OboError("AGENTS_APP_CLIENT_ID is not configured")

    key = (hashlib.sha256(user_token.encode()).hexdigest(), target_scope)
    cached = _cache_get(key)
    if cached:
        return cached

    # One exchange per key at a time: concurrent callers await the same task.
    # shield(): a caller that is cancelled does not cancel it for the others.
    task = _inflight.get(key)
    if task is None:
        task = asyncio.ensure_future(_exchange_and_cache(key, user_token, target_scope))
        _inflight[key] = task
        task.add_done_callback(lambda _t, k=key: _inflight.pop(k, None))
    return await asyncio.shield(task)


async def _exchange_and_cache(key: tuple[str, str], user_token: str, target_scope: str) -> str:
    token, expires_in = await _exchange(user_token, target_scope)
    _cache_put(key, token, expires_in)
    return token


async def _exchange(user_token: str, target_scope: str) -> tuple[str, int]:
    """One OBO exchange (with retries): the token and its lifetime in seconds."""
    s = get_settings()
    data: dict[str, Any] = {
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "client_id": s.agents_app_client_id,
        "requested_token_use": "on_behalf_of",
        "assertion": user_token,
        "scope": target_scope,
    }
    if s.client_secret:
        data["client_secret"] = s.client_secret
    else:
        try:
            data["client_assertion"] = await _client_assertion()
        except Exception as exc:  # noqa: BLE001
            raise OboError(f"Managed identity client assertion failed: {exc}") from exc
        data["client_assertion_type"] = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"

    url = f"https://login.microsoftonline.com/{s.tenant_id}/oauth2/v2.0/token"
    resp: Any = None
    for attempt in range(1, _RETRIES + 2):
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(url, data=data)
        except httpx.TransportError as exc:
            if attempt > _RETRIES:
                raise OboError(f"OBO exchange for {target_scope} failed: {exc}") from exc
            await asyncio.sleep(_retry_wait(None, attempt))
            continue
        if resp.status_code not in _RETRY_STATUSES or attempt > _RETRIES:
            break
        await asyncio.sleep(_retry_wait(resp, attempt))
    if resp.status_code != 200:
        try:
            detail = resp.json().get("error_description") or resp.json().get("error")
        except ValueError:
            detail = resp.text
        raise OboError(f"OBO exchange for {target_scope} failed ({resp.status_code}): {detail}")

    result = resp.json()
    return result["access_token"], int(result.get("expires_in", 3600))


def get_obo_scope_for_agent(agent_name: str) -> str | None:
    """Scope to exchange for when calling `agent_name`, or None to forward the token.

    Only the MCP server has its own API registration. Peer agents share the
    agents registration, so the verified user token is already valid for them.
    """
    if agent_name == "mcp":
        return get_settings().mcp_api_scope
    return None
