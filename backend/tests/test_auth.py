"""Tests for auth token validation and CallerContext (Phase 2.3, 2.4).

Tests JWT validation logic, CallerContext construction from claims,
and the FastAPI dependency behavior.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from fastapi import HTTPException, Request
from stss_shared.auth import (
    CallerContext,
    CallerDep,
    TokenValidationError,
    validate_token,
    verify_token,
)


class TestCallerContext:
    """CallerContext dataclass should store identity fields correctly."""

    def test_minimal_context(self) -> None:
        ctx = CallerContext(subject="sub-1", name="Test User", oid="oid-1")
        assert ctx.subject == "sub-1"
        assert ctx.name == "Test User"
        assert ctx.oid == "oid-1"
        assert ctx.groups == []
        assert ctx.roles == []
        assert ctx.agent_type == ""
        assert ctx.raw_token == ""
        assert ctx.is_obo is False

    def test_full_context(self) -> None:
        ctx = CallerContext(
            subject="sub-2",
            name="Admin User",
            oid="oid-2",
            groups=["HR", "Admin"],
            roles=["admin"],
            agent_type="supervisor",
            raw_token="eyJ...",
            is_obo=True,
        )
        assert ctx.groups == ["HR", "Admin"]
        assert ctx.roles == ["admin"]
        assert ctx.agent_type == "supervisor"
        assert ctx.is_obo is True

    def test_obo_detection(self) -> None:
        """OBO tokens have 'roles' but not 'scp'."""
        ctx = CallerContext(
            subject="app-1",
            name="App Registration",
            oid="oid-app",
            roles=["agent_access"],
            is_obo=True,
        )
        assert ctx.is_obo is True


class TestValidateTokenLocalMode:
    """When tenant_id is empty, tokens should be accepted without verification."""

    @pytest.fixture(autouse=True)
    def _clear_tenant(self, clean_env: None) -> None:  # noqa: ARG002
        from stss_shared.config import get_settings

        get_settings.cache_clear()

    @pytest.mark.asyncio
    async def test_accepts_unverified_token(self) -> None:
        """In local dev mode, any valid JWT structure is accepted."""
        import base64
        import hashlib
        import hmac

        header = (
            base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
            .rstrip(b"=")
            .decode()
        )
        payload = (
            base64.urlsafe_b64encode(
                json.dumps(
                    {"sub": "user1", "name": "Test", "oid": "oid-1", "groups": ["HR"]}
                ).encode()
            )
            .rstrip(b"=")
            .decode()
        )
        sig = (
            base64.urlsafe_b64encode(
                hmac.new(b"key", f"{header}.{payload}".encode(), hashlib.sha256).digest()
            )
            .rstrip(b"=")
            .decode()
        )
        token = f"{header}.{payload}.{sig}"

        request = Request(
            scope={
                "type": "http",
                "headers": [(b"authorization", f"Bearer {token}".encode())],
            }
        )
        ctx = await validate_token(request)
        assert ctx.subject == "user1"
        assert ctx.oid == "oid-1"
        assert ctx.groups == ["HR"]

    @pytest.mark.asyncio
    async def test_missing_bearer_token_raises_401(self) -> None:
        request = Request(scope={"type": "http", "headers": []})
        with pytest.raises(HTTPException) as exc:
            await validate_token(request)
        assert exc.value.status_code == 401
        assert "Missing bearer token" in exc.value.detail

    @pytest.mark.asyncio
    async def test_empty_authorization_raises_401(self) -> None:
        request = Request(scope={"type": "http", "headers": [(b"authorization", b"")]})
        with pytest.raises(HTTPException) as exc:
            await validate_token(request)
        assert exc.value.status_code == 401


class TestValidateTokenWithTenant:
    """When tenant_id is set, tokens should be validated against JWKS."""

    @pytest.fixture(autouse=True)
    def _setup_tenant(self, clean_env: None) -> None:  # noqa: ARG002
        import os

        os.environ["AZURE_TENANT_ID"] = "test-tenant"
        os.environ["AZURE_CLIENT_ID"] = "test-client"
        # Clear the cached settings
        from stss_shared.config import get_settings

        get_settings.cache_clear()

    @pytest.mark.asyncio
    async def test_jwks_fetch_failure(self) -> None:
        """If JWKS endpoint is unreachable, should raise 401."""
        # Create a valid JWT structure so get_unverified_claims passes
        import base64
        import json

        header = (
            base64.urlsafe_b64encode(
                json.dumps({"alg": "RS256", "typ": "JWT", "kid": "test-key"}).encode()
            )
            .rstrip(b"=")
            .decode()
        )
        payload = (
            base64.urlsafe_b64encode(
                json.dumps(
                    {
                        "sub": "user1",
                        "iss": "https://login.microsoftonline.com/test-tenant/v2.0",
                    }
                ).encode()
            )
            .rstrip(b"=")
            .decode()
        )
        sig = base64.urlsafe_b64encode(b"fake").rstrip(b"=").decode()
        token = f"{header}.{payload}.{sig}"

        request = Request(
            scope={
                "type": "http",
                "headers": [(b"authorization", f"Bearer {token}".encode())],
            }
        )
        with patch("stss_shared.auth._get_jwks", side_effect=Exception("JWKS fetch failed")):
            with pytest.raises(HTTPException) as exc:
                await validate_token(request)
            assert exc.value.status_code == 401


class TestVerifyTokenAudience:
    """With a tenant, both the api:// URI and the client ID are valid audiences."""

    @pytest.fixture(autouse=True)
    def _setup_tenant(self, clean_env: None) -> None:  # noqa: ARG002
        import os

        os.environ["AZURE_TENANT_ID"] = "test-tenant"
        os.environ["API_AUDIENCE"] = "api://stss-pilot-agents"
        os.environ["API_CLIENT_ID"] = "agents-client-id"
        from stss_shared.config import get_settings

        get_settings.cache_clear()

    async def _verify(self, claims: dict) -> CallerContext:
        from jose import jwt as jose_jwt

        token = jose_jwt.encode({"sub": "u"}, "k", headers={"kid": "kid-1"})
        with (
            patch("stss_shared.auth._get_jwks", return_value={"keys": [{"kid": "kid-1"}]}),
            patch("stss_shared.auth.jwt.decode", return_value=claims),
        ):
            return await verify_token(token)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("aud", ["api://stss-pilot-agents", "agents-client-id"])
    async def test_accepts_uri_and_client_id(self, aud: str) -> None:
        ctx = await self._verify({"aud": aud, "oid": "o", "groups": ["g"]})
        assert ctx.oid == "o"
        assert ctx.groups == ["g"]

    @pytest.mark.asyncio
    async def test_rejects_other_audience(self) -> None:
        with pytest.raises(TokenValidationError, match="audience"):
            await self._verify({"aud": "api://stss-pilot-mcp", "oid": "o"})

    @pytest.mark.asyncio
    async def test_flags_groups_overage(self) -> None:
        ctx = await self._verify(
            {
                "aud": "agents-client-id",
                "oid": "o",
                "_claim_names": {"groups": "src1"},
                "_claim_sources": {"src1": {"endpoint": "https://graph.microsoft.com/..."}},
            }
        )
        assert ctx.groups_overage is True
        assert ctx.groups == []


class TestCallerDep:
    """CallerDep should be a FastAPI Depends wrapper."""

    def test_caller_dep_is_depends(self) -> None:
        """CallerDep should be a Depends instance wrapping validate_token."""
        from fastapi import params

        assert isinstance(CallerDep, params.Depends)
        # The dependency function should be validate_token
        assert CallerDep.dependency is validate_token
