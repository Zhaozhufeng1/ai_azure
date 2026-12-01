"""One credential per process (stss_shared.azure_auth): one token cache for every module."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import stss_shared.azure_auth as azure_auth
import pytest
from azure.core.credentials import AccessToken


def test_one_credential_for_the_process() -> None:
    with patch("azure.identity.DefaultAzureCredential") as cls:
        first = azure_auth.credential()
        second = azure_auth.credential()
    assert first is second
    cls.assert_called_once_with()


@pytest.mark.asyncio
async def test_modules_share_its_token_cache() -> None:
    """Content Safety, Key Vault, the task tokens and Service Bus all use it."""
    from stss_shared import key_vault, task_token
    from stss_shared.content_safety import _auth_headers

    shared = MagicMock()
    shared.get_token.return_value = AccessToken("shared-token", 0)
    with patch.object(azure_auth, "_credential", shared):
        assert (await _auth_headers())["Authorization"] == "Bearer shared-token"
        assert await key_vault._vault_token() == "shared-token"
        assert (await task_token._vault_headers())["Authorization"] == "Bearer shared-token"
        token = await azure_auth.async_credential().get_token(
            "https://servicebus.azure.net/.default"
        )
    assert token.token == "shared-token"
    assert shared.get_token.call_count == 4


@pytest.mark.asyncio
async def test_closing_the_async_view_keeps_the_credential() -> None:
    shared = MagicMock()
    with patch.object(azure_auth, "_credential", shared):
        async with azure_auth.async_credential():
            pass
    shared.close.assert_not_called()


def test_no_module_creates_its_own_credential() -> None:
    """A credential per module (or per call) means a token cache per module."""
    from pathlib import Path

    shared = Path(azure_auth.__file__).parent
    services = [*shared.glob("*.py"), *(shared.parents[1] / "mcp_server").rglob("*.py")]
    offenders = [
        str(p)
        for p in services
        if p.name != "azure_auth.py" and "DefaultAzureCredential(" in p.read_text()
    ]
    assert offenders == [], "use stss_shared.azure_auth instead"
