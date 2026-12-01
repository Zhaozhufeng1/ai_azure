"""Tests for API gateway enforcement (APIM managed identity token).

The supervisor's ingress is reachable from the internet, so with
REQUIRE_GATEWAY_TOKEN=true its /a2a/tasks endpoint also requires APIM's
managed identity token in X-Gateway-Authorization. A valid user token alone
must not be enough.

Runs in local dev mode (no tenant), where token claims are read without
signature checks, so the real dependencies are exercised end to end.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from stss_shared.a2a import AgentCard
from stss_shared.agent_app import create_agent_app
from stss_shared.auth import TokenValidationError, verify_gateway_token
from stss_shared.content_safety import ModerationResult
from jose import jwt

CARD = AgentCard(name="supervisor", description="test", url="/", skills=[])
TASK = {"turn_id": "t-1", "message": {"role": "user", "content": "hello"}}


def _token(**claims: object) -> str:
    return jwt.encode({"sub": "s", **claims}, "dev")


USER_TOKEN = _token(oid="user-1", groups=["HR"], scp="agent_access")
GATEWAY_TOKEN = _token(oid="apim-mi", roles=["Gateway"])


@pytest.fixture(autouse=True)
def _env(clean_env: None) -> None:  # noqa: ARG001
    os.environ["REQUIRE_GATEWAY_TOKEN"] = "true"
    _clear_settings()


def _clear_settings() -> None:
    from stss_shared.config import get_settings

    get_settings.cache_clear()


class TestVerifyGatewayToken:
    @pytest.mark.asyncio
    async def test_accepts_app_token_with_gateway_role(self) -> None:
        await verify_gateway_token(GATEWAY_TOKEN)

    @pytest.mark.asyncio
    async def test_rejects_token_without_role(self) -> None:
        with pytest.raises(TokenValidationError, match="Gateway"):
            await verify_gateway_token(_token(oid="someone-else", roles=["Reader"]))

    @pytest.mark.asyncio
    async def test_rejects_user_token_even_with_role(self) -> None:
        """Delegated (user) tokens carry `scp`; only APIM's app-only token qualifies."""
        with pytest.raises(TokenValidationError):
            await verify_gateway_token(_token(scp="agent_access", roles=["Gateway"]))

    @pytest.mark.asyncio
    async def test_role_name_is_configurable(self) -> None:
        os.environ["GATEWAY_APP_ROLE"] = "ApimGateway"
        _clear_settings()
        await verify_gateway_token(_token(roles=["ApimGateway"]))
        with pytest.raises(TokenValidationError):
            await verify_gateway_token(GATEWAY_TOKEN)


class TestAgentAppGatewayEnforcement:
    @pytest.fixture(autouse=True)
    def _approve_content(self, inbox: object) -> None:  # noqa: ARG002
        patcher = patch(
            "stss_shared.agent_app.moderate_text",
            AsyncMock(return_value=ModerationResult(approved=True)),
        )
        patcher.start()
        yield
        patcher.stop()

    def _post(self, headers: dict[str, str]) -> object:
        app = create_agent_app(CARD, accept_tasks=True)
        with TestClient(app) as client:
            return client.post("/a2a/tasks", json=TASK, headers=headers)

    def test_direct_call_with_valid_user_token_is_rejected(self) -> None:
        resp = self._post({"Authorization": f"Bearer {USER_TOKEN}"})
        assert resp.status_code == 401
        assert "API gateway" in resp.json()["detail"]

    def test_user_token_in_gateway_header_is_rejected(self) -> None:
        resp = self._post(
            {
                "Authorization": f"Bearer {USER_TOKEN}",
                "X-Gateway-Authorization": f"Bearer {USER_TOKEN}",
            }
        )
        assert resp.status_code == 401

    def test_call_through_gateway_is_accepted(self) -> None:
        resp = self._post(
            {
                "Authorization": f"Bearer {USER_TOKEN}",
                "X-Gateway-Authorization": f"Bearer {GATEWAY_TOKEN}",
            }
        )
        assert resp.status_code == 202
        assert resp.json()["status"] == "submitted"

    def test_gateway_token_does_not_replace_user_token(self) -> None:
        resp = self._post({"X-Gateway-Authorization": f"Bearer {GATEWAY_TOKEN}"})
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Missing bearer token"

    def test_app_only_token_as_user_is_rejected(self) -> None:
        """APIM's own token in Authorization must not be accepted as the user."""
        resp = self._post(
            {
                "Authorization": f"Bearer {GATEWAY_TOKEN}",
                "X-Gateway-Authorization": f"Bearer {GATEWAY_TOKEN}",
            }
        )
        assert resp.status_code == 401
        assert resp.json()["detail"] == "A delegated user token is required"

    def test_not_enforced_when_disabled(self) -> None:
        os.environ["REQUIRE_GATEWAY_TOKEN"] = "false"
        _clear_settings()
        resp = self._post({"Authorization": f"Bearer {USER_TOKEN}"})
        assert resp.status_code == 202

    def test_polling_also_requires_the_gateway(self) -> None:
        """GET /a2a/tasks/{id} is gated like POST: no bypass around APIM."""
        app = create_agent_app(CARD, accept_tasks=True)
        with TestClient(app) as client:
            resp = client.get(
                "/a2a/tasks/any-id", headers={"Authorization": f"Bearer {USER_TOKEN}"}
            )
        assert resp.status_code == 401
        assert "API gateway" in resp.json()["detail"]

    def test_healthz_stays_open(self) -> None:
        with TestClient(create_agent_app(CARD, accept_tasks=True)) as client:
            assert client.get("/healthz").status_code == 200


class TestCallerIdentityFromToken:
    def test_body_caller_fields_are_overwritten(self, inbox: object) -> None:
        """caller_oid / caller_groups in the request body must not be trusted."""
        import asyncio

        os.environ["REQUIRE_GATEWAY_TOKEN"] = "false"
        _clear_settings()
        seen: dict[str, object] = {}

        async def handler(task: object) -> dict:
            seen["oid"] = task.caller_oid
            seen["groups"] = task.caller_groups
            return {"content": "ok"}

        body = {**TASK, "caller_oid": "forged", "caller_groups": ["Executives"]}
        with (
            patch(
                "stss_shared.agent_app.moderate_text",
                AsyncMock(return_value=ModerationResult(approved=True)),
            ),
            patch(
                "stss_shared.task_intake.moderate_text",
                AsyncMock(return_value=ModerationResult(approved=True)),
            ),
        ):
            app = create_agent_app(CARD, accept_tasks=True)
            with TestClient(app) as client:
                resp = client.post(
                    "/a2a/tasks", json=body, headers={"Authorization": f"Bearer {USER_TOKEN}"}
                )
                asyncio.run(inbox.drain(handler, agent=CARD.name))

        assert resp.status_code == 202
        assert seen == {"oid": "user-1", "groups": ["HR"]}
