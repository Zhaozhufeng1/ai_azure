"""Integration tests for AoaiClient (Phase 3.1).

Tests chat() and embed() with mocked httpx to verify correct URL construction,
header propagation, response parsing, and error handling — without requiring
actual APIM or AOAI deployments.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from stss_shared.aoai_client import AoaiClient


@pytest.fixture(autouse=True)
def _setup_env(clean_env: None) -> None:  # noqa: ARG002
    """Set up environment variables for APIM-based AOAI calls."""
    import os

    os.environ["APIM_BASE_URL"] = "https://apim-test.azure-api.net"
    os.environ["AOAI_CHAT_DEPLOYMENT"] = "gpt-4o"
    os.environ["AOAI_CHAT_FALLBACK_DEPLOYMENT"] = "gpt-4o-mini"
    os.environ["AOAI_EMBEDDING_DEPLOYMENT"] = "text-embedding-3-small"
    os.environ["AOAI_API_VERSION"] = "2024-06-01"
    from stss_shared.config import get_settings

    get_settings.cache_clear()


class TestAoaiClientChat:
    """AoaiClient.chat() should call the APIM chat endpoint correctly."""

    @pytest.mark.asyncio
    async def test_chat_returns_content(self) -> None:
        """Chat should return the assistant's message content."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "choices": [{"message": {"content": "Hello! How can I help?"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }

        mock_post = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            client = AoaiClient(bearer_token="test-token")
            result = await client.chat([{"role": "user", "content": "Hi"}])

        assert result == "Hello! How can I help?"

        # Verify the correct URL and headers were used
        call_kwargs = mock_post.call_args[1]
        assert "apim-test.azure-api.net" in mock_post.call_args[0][0]
        assert "gpt-4o" in mock_post.call_args[0][0]
        assert call_kwargs["headers"]["Authorization"] == "Bearer test-token"
        # No APIM subscription key: the Entra token is the only credential.
        assert "Ocp-Apim-Subscription-Key" not in call_kwargs["headers"]
        assert call_kwargs["json"]["messages"] == [{"role": "user", "content": "Hi"}]

    @pytest.mark.asyncio
    async def test_chat_without_token(self) -> None:
        """Chat should work without a bearer token (local dev)."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "choices": [{"message": {"content": "OK"}}],
            "usage": {},
        }

        mock_post = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            client = AoaiClient()
            result = await client.chat([{"role": "user", "content": "Hi"}])

        assert result == "OK"
        # No Authorization header when no token
        call_kwargs = mock_post.call_args[1]
        assert "Authorization" not in call_kwargs["headers"]

    @pytest.mark.asyncio
    async def test_chat_passes_kwargs(self) -> None:
        """Chat should pass extra kwargs (temperature, max_tokens) to the API."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "choices": [{"message": {"content": "Sure"}}],
            "usage": {},
        }

        mock_post = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            client = AoaiClient()
            result = await client.chat(
                [{"role": "user", "content": "Hi"}],
                temperature=0.7,
                max_tokens=100,
            )

        assert result == "Sure"
        assert mock_post.call_args[1]["json"]["temperature"] == 0.7
        assert mock_post.call_args[1]["json"]["max_tokens"] == 100

    @pytest.mark.asyncio
    async def test_chat_raises_on_http_error(self) -> None:
        """Chat should raise on non-2xx responses."""
        mock_response = MagicMock()
        mock_response.status_code = 429
        mock_response.raise_for_status.side_effect = Exception("Rate limited")

        mock_post = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            client = AoaiClient()
            with pytest.raises(Exception, match="Rate limited"):
                await client.chat([{"role": "user", "content": "Hi"}])


def _resp(status: int, content: str = "ok") -> MagicMock:
    import httpx

    r = MagicMock()
    r.status_code = status
    if status >= 400:
        request = httpx.Request("POST", "https://apim-test.azure-api.net")
        r.raise_for_status.side_effect = httpx.HTTPStatusError(
            f"HTTP {status}", request=request, response=httpx.Response(status, request=request)
        )
    r.json.return_value = {"choices": [{"message": {"content": content}}], "usage": {}}
    return r


class TestAoaiClientFallback:
    """chat() switches to AOAI_CHAT_FALLBACK_DEPLOYMENT when the primary is unavailable."""

    async def _chat(self, *responses: object) -> tuple[str, AsyncMock]:
        post = AsyncMock(side_effect=list(responses))
        with patch("httpx.AsyncClient") as mock_client:
            mock_client.return_value.__aenter__.return_value.post = post
            result = await AoaiClient().chat([{"role": "user", "content": "Hi"}])
        return result, post

    @staticmethod
    def _deployments(post: AsyncMock) -> list[str]:
        return [c.args[0].split("/deployments/")[1].split("/")[0] for c in post.call_args_list]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [404, 429, 500, 503])
    async def test_unavailable_primary_falls_back(self, status: int) -> None:
        result, post = await self._chat(_resp(status), _resp(200, "from fallback"))
        assert result == "from fallback"
        assert self._deployments(post) == ["gpt-4o", "gpt-4o-mini"]

    @pytest.mark.asyncio
    async def test_timeout_falls_back(self) -> None:
        import httpx

        result, post = await self._chat(httpx.ReadTimeout("slow"), _resp(200, "from fallback"))
        assert result == "from fallback"
        assert self._deployments(post) == ["gpt-4o", "gpt-4o-mini"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 401, 403])
    async def test_bad_request_does_not_fall_back(self, status: int) -> None:
        """A content filter block (400) or a refused token is not retried elsewhere."""
        import httpx

        with pytest.raises(httpx.HTTPStatusError):
            await self._chat(_resp(status), _resp(200))

    @pytest.mark.asyncio
    async def test_both_unavailable_raises_fallback_error(self) -> None:
        import httpx

        with pytest.raises(httpx.HTTPStatusError, match="HTTP 503"):
            await self._chat(_resp(429), _resp(503))

    @pytest.mark.asyncio
    async def test_no_fallback_configured(self) -> None:
        import os

        import httpx
        from stss_shared.config import get_settings

        os.environ["AOAI_CHAT_FALLBACK_DEPLOYMENT"] = ""
        get_settings.cache_clear()
        with pytest.raises(httpx.HTTPStatusError, match="HTTP 429"):
            await self._chat(_resp(429), _resp(200))


class TestAoaiClientEmbed:
    """AoaiClient.embed() should call the APIM embedding endpoint correctly."""

    @pytest.mark.asyncio
    async def test_embed_returns_vector(self) -> None:
        """Embed should return a list of floats."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "data": [{"embedding": [0.1, 0.2, 0.3]}],
            "usage": {"total_tokens": 3},
        }

        mock_post = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            client = AoaiClient()
            result = await client.embed("Hello world")

        assert result == [0.1, 0.2, 0.3]

        # Verify the correct deployment was used
        assert "text-embedding-3-small" in mock_post.call_args[0][0]
        assert mock_post.call_args[1]["json"]["input"] == "Hello world"

    @pytest.mark.asyncio
    async def test_embed_raises_on_http_error(self) -> None:
        """Embed should raise on non-2xx responses."""
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.raise_for_status.side_effect = Exception("Server error")

        mock_post = AsyncMock(return_value=mock_response)

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_client.return_value.__aenter__.return_value = mock_instance
            mock_instance.post = mock_post

            client = AoaiClient()
            with pytest.raises(Exception, match="Server error"):
                await client.embed("Hello")


class TestAoaiClientManagedIdentity:
    """Specialists call APIM with their own managed identity, not a user token."""

    @pytest.mark.asyncio
    async def test_uses_managed_identity_token_for_agents_api(self) -> None:
        import os

        from stss_shared.config import get_settings

        os.environ["AZURE_TENANT_ID"] = "tenant-1"
        os.environ["API_AUDIENCE"] = "api://stss-pilot-agents"
        get_settings.cache_clear()

        mock_response = MagicMock()
        mock_response.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
        mock_post = AsyncMock(return_value=mock_response)
        mi_token = AsyncMock(return_value="mi-token")

        with (
            patch("httpx.AsyncClient") as mock_client,
            patch("stss_shared.aoai_client._managed_identity_token", mi_token),
        ):
            mock_client.return_value.__aenter__.return_value.post = mock_post
            await AoaiClient(managed_identity=True).chat([{"role": "user", "content": "Hi"}])

        mi_token.assert_awaited_once_with("api://stss-pilot-agents/.default")
        assert mock_post.call_args[1]["headers"]["Authorization"] == "Bearer mi-token"

    @pytest.mark.asyncio
    async def test_no_managed_identity_in_local_dev(self) -> None:
        mock_response = MagicMock()
        mock_response.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
        mock_post = AsyncMock(return_value=mock_response)

        with (
            patch("httpx.AsyncClient") as mock_client,
            patch("stss_shared.aoai_client._managed_identity_token") as mi_token,
        ):
            mock_client.return_value.__aenter__.return_value.post = mock_post
            await AoaiClient(managed_identity=True).chat([{"role": "user", "content": "Hi"}])

        mi_token.assert_not_called()
        assert "Authorization" not in mock_post.call_args[1]["headers"]
