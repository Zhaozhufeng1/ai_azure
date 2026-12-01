"""Tests for observability helpers: redaction, security events and metrics.

Security events and metrics feed Application Insights -> Log Analytics, where
Azure Monitor alerts, the workbook and Sentinel analytics rules query them by
field name (AppTraces.Properties.event_type, AppMetrics.Name). These tests pin
those names and fields.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from stss_shared import telemetry
from stss_shared.redaction import redact
from stss_shared.telemetry import client_ip_of, record_llm_usage, security_event


class TestRedact:
    @pytest.mark.parametrize(
        ("text", "secret", "marker"),
        [
            ("mail jane.doe@contoso.com", "jane.doe@contoso.com", "[EMAIL]"),
            ("call (425) 555-0100", "555-0100", "[PHONE]"),
            ("call +1 425-555-0100", "425-555-0100", "[PHONE]"),
            ("ssn 123-45-6789", "123-45-6789", "[SSN]"),
            ("card 4111 1111 1111 1111", "4111 1111 1111 1111", "[CARD]"),
            ("jwt eyJhbGciOi.eyJzdWIiOiIx.c2ln", "eyJhbGciOi", "[JWT]"),
            ("Authorization: Bearer abc.def-ghi", "abc.def-ghi", "Bearer [REDACTED]"),
        ],
    )
    def test_masks_secrets_and_personal_data(self, text: str, secret: str, marker: str) -> None:
        result = redact(text)
        assert secret not in result
        assert marker in result

    def test_keeps_ordinary_text_dates_and_small_numbers(self) -> None:
        text = "Leave starts 2026-10-31, 25 days, employee 4021"
        assert redact(text) == text

    def test_truncates_long_text(self) -> None:
        result = redact("x" * 1500, max_chars=100)
        assert result.startswith("x" * 100)
        assert "truncated 1400 chars" in result

    def test_empty(self) -> None:
        assert redact(None) == ""
        assert redact("") == ""


class TestSecurityEvent:
    def test_logs_structured_fields_and_counts(self, caplog: pytest.LogCaptureFixture) -> None:
        counter = MagicMock()
        with (
            caplog.at_level(logging.WARNING, logger="stss.security"),
            patch("stss_shared.telemetry._instrument", return_value=counter),
        ):
            security_event(
                "delegation_denied",
                "not in group",
                caller_oid="user-1",
                client_ip="203.0.113.7",
                target="hr",
            )

        (record,) = caplog.records
        # These Properties are what the Sentinel rules and alerts match on.
        assert record.event_category == "security"
        assert record.event_type == "delegation_denied"
        assert record.reason == "not in group"
        assert record.caller_oid == "user-1"
        assert record.client_ip == "203.0.113.7"
        assert record.target == "hr"
        assert record.levelno == logging.WARNING
        counter.add.assert_called_once()
        assert counter.add.call_args.args[1]["event_type"] == "delegation_denied"


class TestClientIp:
    def test_first_forwarded_hop(self) -> None:
        request = MagicMock()
        request.headers = {"X-Forwarded-For": "203.0.113.7, 10.0.0.4"}
        assert client_ip_of(request) == "203.0.113.7"

    def test_falls_back_to_peer(self) -> None:
        request = MagicMock()
        request.headers = {}
        request.client.host = "10.0.0.9"
        assert client_ip_of(request) == "10.0.0.9"


class TestLlmMetrics:
    def test_records_tokens_and_duration(self) -> None:
        instruments: dict[str, MagicMock] = {}

        def fake_instrument(kind: str, name: str, *_args: object) -> MagicMock:
            return instruments.setdefault(name, MagicMock())

        with patch("stss_shared.telemetry._instrument", side_effect=fake_instrument):
            record_llm_usage(
                "chat",
                "gpt-5-mini",
                {"prompt_tokens": 12, "completion_tokens": 30, "total_tokens": 42},
                850.0,
                True,
            )

        assert instruments[telemetry.METRIC_LLM_TOKENS].add.call_args.args[0] == 42
        assert instruments[telemetry.METRIC_LLM_PROMPT_TOKENS].add.call_args.args[0] == 12
        assert instruments[telemetry.METRIC_LLM_COMPLETION_TOKENS].add.call_args.args[0] == 30
        duration = instruments[telemetry.METRIC_LLM_DURATION].record.call_args
        assert duration.args[0] == 850.0
        assert duration.args[1]["deployment"] == "gpt-5-mini"

    def test_failed_call_records_duration_only(self) -> None:
        instruments: dict[str, MagicMock] = {}

        def fake_instrument(kind: str, name: str, *_args: object) -> MagicMock:
            return instruments.setdefault(name, MagicMock())

        with patch("stss_shared.telemetry._instrument", side_effect=fake_instrument):
            record_llm_usage("chat", "gpt-5-mini", None, 30_000.0, False)

        assert set(instruments) == {telemetry.METRIC_LLM_DURATION}
        assert instruments[telemetry.METRIC_LLM_DURATION].record.call_args.args[1]["success"] == (
            "false"
        )

    @pytest.mark.asyncio
    async def test_aoai_client_records_usage(self, clean_env: None) -> None:  # noqa: ARG002
        from stss_shared.aoai_client import AoaiClient

        response = MagicMock()
        response.json.return_value = {
            "choices": [{"message": {"content": "hi"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }
        client = AsyncMock()
        client.post.return_value = response
        with (
            patch("httpx.AsyncClient") as client_cls,
            patch("stss_shared.aoai_client.record_llm_usage") as record,
        ):
            client_cls.return_value.__aenter__.return_value = client
            await AoaiClient(bearer_token="t").chat([{"role": "user", "content": "hi"}])

        operation, _deployment, usage, _duration, success = record.call_args.args
        assert operation == "chat"
        assert usage["total_tokens"] == 7
        assert success is True


class TestAuthSecurityEvents:
    def _request(self, headers: dict[str, str]) -> MagicMock:
        request = MagicMock()
        request.headers = headers
        request.client.host = "198.51.100.9"
        return request

    @pytest.mark.asyncio
    async def test_missing_token_is_a_security_event(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from stss_shared.auth import validate_token

        with caplog.at_level(logging.WARNING, logger="stss.security"), pytest.raises(HTTPException):
            await validate_token(self._request({}))

        (record,) = caplog.records
        assert record.event_type == "token_rejected"
        assert record.client_ip == "198.51.100.9"

    @pytest.mark.asyncio
    async def test_gateway_bypass_is_a_security_event(
        self,
        caplog: pytest.LogCaptureFixture,
        clean_env: None,  # noqa: ARG002
    ) -> None:
        import os

        from stss_shared.auth import require_gateway
        from stss_shared.config import get_settings

        os.environ["REQUIRE_GATEWAY_TOKEN"] = "true"
        get_settings.cache_clear()
        with caplog.at_level(logging.WARNING, logger="stss.security"), pytest.raises(HTTPException):
            await require_gateway(self._request({"Authorization": "Bearer user-token"}))

        (record,) = caplog.records
        assert record.event_type == "gateway_bypass"


class TestUserTokenRequired:
    """The MCP server only accepts delegated (user) tokens."""

    @pytest.mark.asyncio
    async def test_app_only_token_is_rejected(
        self,
        caplog: pytest.LogCaptureFixture,
        clean_env: None,  # noqa: ARG002
    ) -> None:
        from stss_shared.auth import validate_user_token
        from jose import jwt

        app_token = jwt.encode({"sub": "app", "oid": "app-1", "roles": ["Agent"]}, "dev")
        request = MagicMock()
        request.headers = {"Authorization": f"Bearer {app_token}"}
        request.client.host = "10.0.0.5"

        with (
            caplog.at_level(logging.WARNING, logger="stss.security"),
            pytest.raises(HTTPException) as exc,
        ):
            await validate_user_token(request)

        assert exc.value.status_code == 401
        assert caplog.records[-1].event_type == "app_token_as_user"

    @pytest.mark.asyncio
    async def test_user_token_is_accepted(self, clean_env: None) -> None:  # noqa: ARG002
        from stss_shared.auth import validate_user_token
        from jose import jwt

        user_token = jwt.encode({"sub": "u", "oid": "user-1", "scp": "tool_access"}, "dev")
        request = MagicMock()
        request.headers = {"Authorization": f"Bearer {user_token}"}

        caller = await validate_user_token(request)
        assert caller.oid == "user-1"
