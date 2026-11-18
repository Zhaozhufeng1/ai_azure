"""Entra ID JWT validation for incoming requests (OIDC bearer tokens).

Validates tokens issued by Entra ID and exposes the caller's identity and
group claims so they can be propagated to downstream services (e.g. AI Search
security trimming).

Supports ABAC model: all agents share one app registration. Access control
is done via custom claims (agent_type, roles) evaluated at the data layer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import httpx
from fastapi import Depends, HTTPException, Request
from jose import jwt

from .config import get_settings
from .telemetry import client_ip_of, security_event

logger = logging.getLogger(__name__)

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
    # True when the user is in too many groups for the token (>200) and Entra
    # replaced the `groups` claim with a Graph reference. `groups` is then empty,
    # so group-based checks fail closed.
    groups_overage: bool = False
    # The user's sign-in name (preferred_username, or upn in v1 tokens); empty
    # for app tokens. `name` is the display name, falling back to it.
    username: str = ""


async def _get_jwks(tenant_id: str) -> dict:
    global _JWKS_CACHE
    if _JWKS_CACHE is None:
        url = f"https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys"
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            _JWKS_CACHE = resp.json()
    return _JWKS_CACHE


class TokenValidationError(Exception):
    """Raised when a bearer token is missing or fails validation."""


async def _verified_claims(token: str, audiences: set[str] | None = None) -> dict:
    """Return the claims of `token` after checking signature, issuer and audience.

    `audiences` defaults to this service's own API (API_AUDIENCE, API_CLIENT_ID).
    """
    settings = get_settings()
    if not token:
        raise TokenValidationError("Missing bearer token")

    # In local/dev mode (no tenant configured) accept unverified claims.
    if not settings.tenant_id:
        try:
            claims = jwt.get_unverified_claims(token)
        except Exception as exc:  # noqa: BLE001
            raise TokenValidationError(f"Invalid token: {exc}") from exc
    else:
        try:
            jwks = await _get_jwks(settings.tenant_id)
        except Exception as exc:  # noqa: BLE001
            raise TokenValidationError(f"Failed to fetch signing keys: {exc}") from exc
        try:
            header = jwt.get_unverified_header(token)
        except Exception as exc:  # noqa: BLE001
            raise TokenValidationError(f"Invalid token: {exc}") from exc
        key = next((k for k in jwks["keys"] if k["kid"] == header.get("kid")), None)
        if key is None:
            raise TokenValidationError("Signing key not found")
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=[header["alg"]],
                issuer=f"https://login.microsoftonline.com/{settings.tenant_id}/v2.0",
                # Checked below: v2 tokens use the client ID, v1 the api:// URI.
                options={"verify_aud": False},
            )
        except Exception as exc:  # noqa: BLE001
            raise TokenValidationError(f"Invalid token: {exc}") from exc
        allowed = audiences or {a for a in (settings.api_audience, settings.api_client_id) if a}
        if claims.get("aud") not in allowed:
            raise TokenValidationError(f"Invalid token: audience {claims.get('aud')!r}")
    return claims


async def verify_token(
    token: str, audiences: set[str] | None = None, require_delegated: bool = False
) -> CallerContext:
    """Validate a raw bearer token and return the caller.

    Used by the FastAPI dependency below and by message-bus workers, which
    receive the user's MCP token inside a task message (`audiences` = the MCP
    API, `require_delegated` = it must be a user token, not an app token).
    """
    claims = await _verified_claims(token, audiences)
    if require_delegated and "scp" not in claims:
        raise TokenValidationError("A delegated user token is required")

    # Determine if this is an OBO token (app-only) vs user token
    is_obo = "roles" in claims and "scp" not in claims

    # Extract ABAC claims
    # agent_type is a custom claim set on the managed identity token
    agent_type = claims.get("agent_type", "")

    groups_overage = "groups" not in claims and "groups" in claims.get("_claim_names", {})
    if groups_overage:
        logger.warning("Token for oid=%s has a groups overage claim", claims.get("oid", ""))

    return CallerContext(
        subject=claims.get("sub", ""),
        name=claims.get("name", claims.get("preferred_username", "")),
        oid=claims.get("oid", ""),
        groups=claims.get("groups", []),
        roles=claims.get("roles", []),
        agent_type=agent_type,
        raw_token=token,
        is_obo=is_obo,
        groups_overage=groups_overage,
        username=claims.get("preferred_username", claims.get("upn", "")),
    )


async def validate_token(request: Request) -> CallerContext:
    """FastAPI dependency: validate the bearer token and return the caller."""
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        security_event("token_rejected", "Missing bearer token", client_ip=client_ip_of(request))
        raise HTTPException(status_code=401, detail="Missing bearer token")
    try:
        return await verify_token(auth.split(" ", 1)[1])
    except TokenValidationError as exc:
        security_event("token_rejected", str(exc), client_ip=client_ip_of(request))
        raise HTTPException(status_code=401, detail=str(exc)) from exc


async def validate_user_token(request: Request) -> CallerContext:
    """FastAPI dependency: like validate_token, but the token must be a user's.

    Used by the MCP server: every legitimate caller (a specialist acting for a
    user) presents the user's MCP token, so an app-only token (no `scp`) is
    rejected rather than treated as a caller with no groups.
    """
    caller = await validate_token(request)
    if not caller.raw_token or "scp" not in jwt.get_unverified_claims(caller.raw_token):
        security_event(
            "app_token_as_user",
            "App-only token on an endpoint that requires a user token",
            caller_oid=caller.oid,
            client_ip=client_ip_of(request),
        )
        raise HTTPException(status_code=401, detail="A delegated user token is required")
    return caller


async def verify_gateway_token(token: str) -> None:
    """Check that `token` is APIM's managed identity token for this API.

    APIM sends it in X-Gateway-Authorization alongside the user's token. It must
    be an app-only token (no `scp`) carrying the gateway app role, which is
    assigned only to APIM's managed identity.
    """
    claims = await _verified_claims(token)
    role = get_settings().gateway_app_role
    if "scp" in claims or role not in claims.get("roles", []):
        raise TokenValidationError(f"Gateway token lacks the '{role}' app role")


async def require_gateway(request: Request) -> None:
    """FastAPI dependency: reject requests that did not come through APIM.

    Enabled with REQUIRE_GATEWAY_TOKEN=true (the supervisor, whose ingress is
    reachable from the internet). A valid user token alone is not enough.
    """
    if not get_settings().require_gateway_token:
        return
    header = request.headers.get("X-Gateway-Authorization", "")
    if not header.startswith("Bearer "):
        security_event(
            "gateway_bypass",
            "No gateway token: called around APIM",
            client_ip=client_ip_of(request),
        )
        raise HTTPException(status_code=401, detail="Request must come through the API gateway")
    try:
        await verify_gateway_token(header.split(" ", 1)[1])
    except TokenValidationError as exc:
        security_event("gateway_bypass", str(exc), client_ip=client_ip_of(request))
        raise HTTPException(
            status_code=401, detail=f"Request must come through the API gateway: {exc}"
        ) from exc

    # The caller must be a user (delegated token with `scp`). Guards against an
    # app-only token, e.g. APIM's own, arriving in Authorization and being
    # treated as the user. Full validation happens in validate_token.
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        try:
            user_claims = jwt.get_unverified_claims(auth.split(" ", 1)[1])
        except Exception:  # noqa: BLE001
            user_claims = {}
        if "scp" not in user_claims:
            security_event(
                "app_token_as_user",
                "App-only token in Authorization",
                caller_oid=str(user_claims.get("oid", "")),
                client_ip=client_ip_of(request),
            )
            raise HTTPException(status_code=401, detail="A delegated user token is required")


CallerDep = Depends(validate_token)
