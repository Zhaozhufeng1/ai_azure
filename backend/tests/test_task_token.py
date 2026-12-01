"""Tests for sealing the MCP token carried in Service Bus task messages.

Key Vault wrap/unwrap is replaced with a reversible fake keyed by key ID, so
these tests exercise the AES-GCM envelope, target binding and fail-closed rules.
"""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest
from stss_shared.task_token import TaskTokenError, open_sealed, seal

KEYS = {
    "hr": "https://kv-test.vault.azure.net/keys/task-token-hr",
    "research": "https://kv-test.vault.azure.net/keys/task-token-research",
}
TOKEN = "eyJ.header.payload.signature"


async def _fake_key_operation(key_id: str, operation: str, value: bytes) -> bytes:
    """Reversible stand-in for Key Vault: the wrapped key records which key wrapped it."""
    tag = key_id.encode() + b"|"
    if operation == "wrapkey":
        return tag + value
    if not value.startswith(tag):
        raise TaskTokenError("Key Vault unwrapkey failed (400)")
    return value[len(tag) :]


@pytest.fixture(autouse=True)
def _env(clean_env: None) -> None:  # noqa: ARG001
    os.environ["AZURE_TENANT_ID"] = "tenant-1"
    os.environ["TASK_TOKEN_KEYS"] = json.dumps(KEYS)
    _clear()


def _clear() -> None:
    from stss_shared.config import get_settings

    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _fake_vault() -> None:
    with patch("stss_shared.task_token._key_operation", _fake_key_operation):
        yield


class TestSealAndOpen:
    @pytest.mark.asyncio
    async def test_round_trip(self) -> None:
        sealed = await seal(TOKEN, "hr")
        assert await open_sealed(sealed, "hr") == TOKEN

    @pytest.mark.asyncio
    async def test_sealed_form_has_no_clear_token(self) -> None:
        sealed = await seal(TOKEN, "hr")
        assert TOKEN not in json.dumps(sealed)
        assert sealed["kid"] == KEYS["hr"]

    @pytest.mark.asyncio
    async def test_other_specialist_cannot_open(self) -> None:
        sealed = await seal(TOKEN, "hr")
        with pytest.raises(TaskTokenError):
            await open_sealed(sealed, "research")

    @pytest.mark.asyncio
    async def test_key_named_in_message_is_ignored(self) -> None:
        """A message cannot point the specialist at a different key."""
        sealed = await seal(TOKEN, "research")
        sealed["kid"] = KEYS["hr"]
        with pytest.raises(TaskTokenError):
            await open_sealed(sealed, "hr")

    @pytest.mark.asyncio
    async def test_tampered_ciphertext_is_rejected(self) -> None:
        sealed = await seal(TOKEN, "hr")
        sealed["ciphertext"] = sealed["ciphertext"][:-4] + "AAAA"
        with pytest.raises(TaskTokenError, match="decryption failed"):
            await open_sealed(sealed, "hr")


class TestFailClosed:
    @pytest.mark.asyncio
    async def test_seal_without_key_raises_in_azure(self) -> None:
        with pytest.raises(TaskTokenError, match="No task token key"):
            await seal(TOKEN, "finance")

    @pytest.mark.asyncio
    async def test_plain_token_rejected_in_azure(self) -> None:
        with pytest.raises(TaskTokenError, match="Unsealed"):
            await open_sealed({"plain": TOKEN}, "hr")

    @pytest.mark.asyncio
    async def test_missing_token_rejected(self) -> None:
        with pytest.raises(TaskTokenError, match="Missing"):
            await open_sealed(None, "hr")

    @pytest.mark.asyncio
    async def test_unknown_algorithm_rejected(self) -> None:
        with pytest.raises(TaskTokenError, match="algorithm"):
            await open_sealed({"alg": "none", "ciphertext": TOKEN}, "hr")


class TestLocalDev:
    @pytest.mark.asyncio
    async def test_plain_round_trip_without_tenant_or_keys(self) -> None:
        os.environ["AZURE_TENANT_ID"] = ""
        os.environ["TASK_TOKEN_KEYS"] = "{}"
        _clear()
        sealed = await seal(TOKEN, "hr")
        assert sealed == {"plain": TOKEN}
        assert await open_sealed(sealed, "hr") == TOKEN
