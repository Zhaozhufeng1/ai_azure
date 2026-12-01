"""Entra tokens for the runner: the operator's own (az login), cached until near expiry."""

from __future__ import annotations

import time
from typing import Any

_REFRESH_BEFORE_S = 300


class TokenProvider:
    def __init__(self, credential: Any = None) -> None:
        if credential is None:
            from azure.identity import (
                AzureCliCredential,
                ChainedTokenCredential,
                EnvironmentCredential,
            )

            # az login first (operators); a service principal from the environment otherwise.
            credential = ChainedTokenCredential(AzureCliCredential(), EnvironmentCredential())
        self._credential = credential
        self._cache: dict[str, tuple[str, float]] = {}

    def token(self, scope: str) -> str:
        cached = self._cache.get(scope)
        if cached and cached[1] - time.time() > _REFRESH_BEFORE_S:
            return cached[0]
        access = self._credential.get_token(scope)
        self._cache[scope] = (access.token, float(access.expires_on))
        return access.token
