"""Entra ID JWT validation for incoming requests (OIDC bearer tokens).

Validates tokens issued by Entra ID and exposes the caller's identity and
group claims so they can be propagated to downstream services (e.g. AI Search
security trimming).

Supports ABAC model: all agents share one app registration. Access control
is done via custom claims (agent_type, roles) evaluated at the data layer.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx
from fastapi import Depends, HTTPException, Request
from jose import jwt

from .config import get_settings

_JWKS_CACHE: dict | None = None


@dataclass
class CallerContext:
    """Identity extracted from a validated access token."""

    subject: str
    name: str
    oid: str
    groups: list[str] = field(default_factory=list)
    roles: list[str] = field(default_factory=list)
    agent_type: str = ""  # ABAC: agent type claim (e.g. "supervisor", "research")
    raw_token: str = ""
    is_obo: bool = False  # True if this is an OBO token (app-only auth)


async def _get_jwks(tenant_id: str) -> dict:
    global _JWKS_CACHE
    if _JWKS_CACHE is None:
        url = f"https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys"
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            _JWKS_CACHE = resp.json()
    return _JWKS_CACHE


async def validate_token(request: Request) -> CallerContext:
    """FastAPI dependency: validate the bearer token and return the caller."""
    settings = get_settings()
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    token = auth.split(" ", 1)[1]

    # In local/dev mode (no tenant configured) accept unverified claims.
    if not settings.tenant_id:
        claims = jwt.get_unverified_claims(token)
    else:
        try:
            jwks = await _get_jwks(settings.tenant_id)
        except Exception as exc:  # noqa: BLE001
            msg = f"Failed to fetch signing keys: {exc}"
            raise HTTPException(status_code=401, detail=msg) from exc
        header = jwt.get_unverified_header(token)
        key = next((k for k in jwks["keys"] if k["kid"] == header["kid"]), None)
        if key is None:
            raise HTTPException(status_code=401, detail="Signing key not found")
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=[header["alg"]],
                audience=settings.api_audience,
                issuer=f"https://login.microsoftonline.com/{settings.tenant_id}/v2.0",
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=401, detail=f"Invalid token: {exc}") from exc

    # Determine if this is an OBO token (app-only) vs user token
    is_obo = "roles" in claims and "scp" not in claims

    # Extract ABAC claims
    # agent_type is a custom claim set on the managed identity token
    agent_type = claims.get("agent_type", "")

    return CallerContext(
        subject=claims.get("sub", ""),
        name=claims.get("name", claims.get("preferred_username", "")),
        oid=claims.get("oid", ""),
        groups=claims.get("groups", []),
        roles=claims.get("roles", []),
        agent_type=agent_type,
        raw_token=token,
        is_obo=is_obo,
    )


CallerDep = Depends(validate_token)
