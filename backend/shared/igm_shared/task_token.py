"""Sealing of the MCP token carried in Service Bus task messages.

The supervisor sends each specialist an MCP-only token (obtained by OBO) inside
the task message. Messages can be read by anyone with access to the topic, the
portal's Service Bus Explorer, or the dead-letter queue, so the token is never
stored in clear text:

  - A fresh AES-256-GCM key encrypts the token. The target specialist's name is
    bound as associated data, so a sealed token cannot be moved to another
    specialist's message.
  - That AES key is wrapped (RSA-OAEP-256) with the target specialist's own Key
    Vault key. Only that specialist's managed identity may unwrap with it.

Key IDs come from TASK_TOKEN_KEYS (specialist -> Key Vault key ID). In local dev
without a tenant and without keys, the token travels as {"plain": token}; with
a tenant configured, plain tokens are rejected and sealing failures raise.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import get_settings

_VAULT_SCOPE = "https://vault.azure.net/.default"
_KV_API_VERSION = "7.4"
_ALG = "RSA-OAEP-256+A256GCM"
_credential: Any = None


class TaskTokenError(Exception):
    """Raised when a task token cannot be sealed or opened."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _key_ids() -> dict[str, str]:
    try:
        keys = json.loads(get_settings().task_token_keys or "{}")
    except json.JSONDecodeError as exc:
        raise TaskTokenError(f"TASK_TOKEN_KEYS is not valid JSON: {exc}") from exc
    if not isinstance(keys, dict):
        raise TaskTokenError("TASK_TOKEN_KEYS must be a JSON object")
    return keys


async def _vault_headers() -> dict[str, str]:
    global _credential
    if _credential is None:
        # Sync credential (the aio variant needs aiohttp); reused for its token cache.
        from azure.identity import DefaultAzureCredential

        _credential = DefaultAzureCredential()
    token = await asyncio.to_thread(_credential.get_token, _VAULT_SCOPE)
    return {"Authorization": f"Bearer {token.token}"}


async def _key_operation(key_id: str, operation: str, value: bytes) -> bytes:
    """Run wrapkey/unwrapkey on a Key Vault key and return the result bytes."""
    url = f"{key_id.rstrip('/')}/{operation}?api-version={_KV_API_VERSION}"
    try:
        headers = await _vault_headers()
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                url, headers=headers, json={"alg": "RSA-OAEP-256", "value": _b64(value)}
            )
    except Exception as exc:  # noqa: BLE001
        raise TaskTokenError(f"Key Vault {operation} failed: {exc}") from exc
    if resp.status_code != 200:
        raise TaskTokenError(f"Key Vault {operation} failed ({resp.status_code})")
    return _unb64(resp.json()["value"])


async def seal(token: str, target: str) -> dict[str, str]:
    """Encrypt `token` so only the `target` specialist can read it."""
    key_id = _key_ids().get(target)
    if not key_id:
        if get_settings().tenant_id:
            raise TaskTokenError(f"No task token key configured for '{target}'")
        return {"plain": token}

    cek = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    ciphertext = AESGCM(cek).encrypt(nonce, token.encode(), target.encode())
    wrapped = await _key_operation(key_id, "wrapkey", cek)
    return {
        "alg": _ALG,
        "kid": key_id,
        "wrapped_key": _b64(wrapped),
        "nonce": _b64(nonce),
        "ciphertext": _b64(ciphertext),
    }


async def open_sealed(sealed: Any, target: str) -> str:
    """Decrypt a token sealed for `target` (this specialist)."""
    if not isinstance(sealed, dict):
        raise TaskTokenError("Missing task token")
    if "plain" in sealed:
        if get_settings().tenant_id:
            raise TaskTokenError("Unsealed task token rejected")
        return str(sealed["plain"])
    if sealed.get("alg") != _ALG:
        raise TaskTokenError(f"Unsupported task token algorithm {sealed.get('alg')!r}")

    # Only unwrap with this specialist's configured key, never a key named by the message.
    key_id = _key_ids().get(target)
    if not key_id:
        raise TaskTokenError(f"No task token key configured for '{target}'")
    try:
        wrapped = _unb64(sealed["wrapped_key"])
        nonce = _unb64(sealed["nonce"])
        ciphertext = _unb64(sealed["ciphertext"])
    except (KeyError, ValueError) as exc:
        raise TaskTokenError(f"Malformed task token: {exc}") from exc
    cek = await _key_operation(key_id, "unwrapkey", wrapped)
    try:
        return AESGCM(cek).decrypt(nonce, ciphertext, target.encode()).decode()
    except Exception as exc:  # noqa: BLE001
        raise TaskTokenError("Task token decryption failed") from exc
