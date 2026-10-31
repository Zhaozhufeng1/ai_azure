"""Tests for content safety moderation (Phase 2.6).

Tests moderate_text() with various inputs, mock API responses,
and the local-dev skip behavior.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from igm_shared.content_safety import ModerationResult, ModerationSeverity, moderate_text


def _make_mock_post(status_code: int = 200, json_data: dict | None = None) -> AsyncMock:
    """Create a mock for httpx.AsyncClient.post that returns the given response."""
    mock_response = MagicMock()
    mock_response.status_code = status_code
    mock_response.json.return_value = json_data or {}
    if status_code >= 400:
        mock_response.raise_for_status.side_effect = Exception(f"HTTP {status_code}")

    mock_post = AsyncMock(return_value=mock_response)
    return mock_post


class TestModerateTextLocalDev:
    """When content_safety_endpoint is not configured, moderation should be skipped."""

    @pytest.fixture(autouse=True)
    def _clear_endpoint(self, clean_env: None) -> None:  # noqa: ARG002
        import os

        os.environ["CONTENT_SAFETY_ENDPOINT"] = ""
        from igm_shared.config import get_settings

        get_settings.cache_clear()

    @pytest.mark.asyncio
    async def test_returns_safe_when_not_configured(self) -> None:
        result = await moderate_text("Some text")
        assert result.approved is True
        assert result.severity == ModerationSeverity.SAFE

    @pytest.mark.asyncio
    async def test_returns_safe_for_harmful_text_when_not_configured(self) -> None:
        """In local dev, even harmful text is allowed."""
        result = await moderate_text("I hate everyone")
        assert result.approved is True


class TestModerateTextWithEndpoint:
    """When content_safety_endpoint is configured, moderation should call the API."""

    @pytest.fixture(autouse=True)
    def _setup_endpoint(self, clean_env: None) -> None:  # noqa: ARG002
        import os

        os.environ["CONTENT_SAFETY_ENDPOINT"] = "https://cs.example.com"
        os.environ["CONTENT_SAFETY_KEY"] = "cs-key"
        from igm_shared.config import get_settings

        get_settings.cache_clear()

    @pytest.mark.asyncio
    async def test_safe_text_returns_approved(self) -> None:
        """Safe text should return approved=True with SAFE severity."""
        mock_post = _make_mock_post(
            json_data={
                "categoriesAnalysis": [
                    {"category": "Hate", "severity": 0},
                    {"category": "Sexual", "severity": 0},
                    {"category": "SelfHarm", "severity": 0},
                    {"category": "Violence", "severity": 0},
                ]
            }
        )

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            result = await moderate_text("Hello, how are you?")

        assert result.approved is True
        assert result.severity == ModerationSeverity.SAFE
        assert result.reason == ""

    @pytest.mark.asyncio
    async def test_high_severity_text_is_blocked(self) -> None:
        """Text with MEDIUM or HIGH severity should be blocked."""
        mock_post = _make_mock_post(
            json_data={
                "categoriesAnalysis": [
                    {"category": "Hate", "severity": 0},
                    {"category": "Sexual", "severity": 2},  # MEDIUM
                    {"category": "SelfHarm", "severity": 0},
                    {"category": "Violence", "severity": 0},
                ]
            }
        )

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            result = await moderate_text("Some inappropriate content")

        assert result.approved is False
        assert result.severity == ModerationSeverity.MEDIUM
        assert "Sexual" in result.reason

    @pytest.mark.asyncio
    async def test_low_severity_is_allowed(self) -> None:
        """LOW severity should still be approved."""
        mock_post = _make_mock_post(
            json_data={
                "categoriesAnalysis": [
                    {"category": "Hate", "severity": 1},  # LOW
                    {"category": "Sexual", "severity": 0},
                    {"category": "SelfHarm", "severity": 0},
                    {"category": "Violence", "severity": 0},
                ]
            }
        )

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            result = await moderate_text("Mildly offensive text")

        assert result.approved is True
        assert result.severity == ModerationSeverity.LOW

    @pytest.mark.asyncio
    async def test_multiple_categories_flagged(self) -> None:
        """Multiple categories at MEDIUM+ should all be reported."""
        mock_post = _make_mock_post(
            json_data={
                "categoriesAnalysis": [
                    {"category": "Hate", "severity": 3},  # HIGH
                    {"category": "Sexual", "severity": 0},
                    {"category": "SelfHarm", "severity": 2},  # MEDIUM
                    {"category": "Violence", "severity": 3},  # HIGH
                ]
            }
        )

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            result = await moderate_text("Very harmful text")

        assert result.approved is False
        assert result.severity == ModerationSeverity.HIGH
        assert "Hate" in result.reason
        assert "SelfHarm" in result.reason
        assert "Violence" in result.reason

    @pytest.mark.asyncio
    async def test_uses_content_safety_key(self) -> None:
        """With CONTENT_SAFETY_KEY set, the key (not a bearer token) authenticates."""
        mock_post = _make_mock_post()

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            await moderate_text("Hello")

        headers = mock_post.call_args.kwargs["headers"]
        assert headers["Ocp-Apim-Subscription-Key"] == "cs-key"
        assert "Authorization" not in headers

    @pytest.mark.asyncio
    async def test_uses_managed_identity_without_key(self) -> None:
        """Without a key, a managed identity token for Cognitive Services is used."""
        import os

        import igm_shared.content_safety as cs

        os.environ["CONTENT_SAFETY_KEY"] = ""
        from igm_shared.config import get_settings

        get_settings.cache_clear()

        credential = MagicMock()
        credential.get_token.return_value = MagicMock(token="mi-token")
        mock_post = _make_mock_post()

        with (
            patch.object(cs, "_credential", credential),
            patch("httpx.AsyncClient") as mock_client,
        ):
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            await moderate_text("Hello")

        credential.get_token.assert_called_once_with("https://cognitiveservices.azure.com/.default")
        assert mock_post.call_args.kwargs["headers"]["Authorization"] == "Bearer mi-token"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [401, 403])
    async def test_auth_failure_fails_closed(self, status_code: int) -> None:
        """401/403 must block content rather than pass it through unmoderated."""
        mock_post = _make_mock_post(status_code=status_code)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            result = await moderate_text("Some text")

        assert result.approved is False
        assert "Content safety unavailable" in result.reason

    @pytest.mark.asyncio
    async def test_api_error_raises(self) -> None:
        """Non-auth errors (e.g., 500) should raise."""
        mock_post = _make_mock_post(status_code=500)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            with pytest.raises(Exception, match="HTTP 500"):
                await moderate_text("Some text")


class TestModerationResult:
    """ModerationResult dataclass should store results correctly."""

    def test_default_construction(self) -> None:
        result = ModerationResult(approved=True)
        assert result.approved is True
        assert result.severity == ModerationSeverity.SAFE
        assert result.categories == {}
        assert result.reason == ""

    def test_full_construction(self) -> None:
        result = ModerationResult(
            approved=False,
            severity=ModerationSeverity.HIGH,
            categories={"Hate": 3},
            reason="Content blocked: Hate",
        )
        assert result.approved is False
        assert result.severity == ModerationSeverity.HIGH
        assert result.categories == {"Hate": 3}
        assert result.reason == "Content blocked: Hate"
