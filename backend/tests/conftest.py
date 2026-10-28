"""Shared fixtures for all backend tests."""

from __future__ import annotations

import os
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture(autouse=True)
def _reset_globals() -> Any:
    """Reset global state between tests.

    Many modules use module-level caches (e.g., _JWKS_CACHE, _bucket, _tracer).
    This fixture ensures each test starts with a clean slate.
    """
    # Reset rate limiter global
    from igm_shared.rate_limiter import _bucket

    global _bucket  # noqa: PLW0602
    _bucket = None

    # Reset JWKS cache
    from igm_shared.auth import _JWKS_CACHE

    global _JWKS_CACHE  # noqa: PLW0602
    _JWKS_CACHE = None

    yield


@pytest.fixture
def clean_env() -> Any:
    """Provide a clean environment with minimal required vars.

    Sets env vars to known values for deterministic tests, then restores
    the original environment after the test.
    """
    original = dict(os.environ)
    os.environ.clear()
    os.environ["AZURE_TENANT_ID"] = ""
    os.environ["AZURE_CLIENT_ID"] = ""
    os.environ["APIM_BASE_URL"] = "http://test-apim:9000"
    os.environ["APIM_SUBSCRIPTION_KEY"] = "test-key"
    os.environ["SERVICE_BUS_CONNECTION_STRING"] = ""
    os.environ["SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE"] = ""
    yield
    os.environ.clear()
    os.environ.update(original)


@pytest.fixture
def mock_httpx_client() -> Any:
    """Fixture that patches httpx.AsyncClient for all tests.

    Usage:
        async with mock_httpx_client as client:
            client.get.return_value = mock_response
    """
    with patch("httpx.AsyncClient", autospec=True) as mock:
        mock_instance = AsyncMock()
        mock.return_value.__aenter__.return_value = mock_instance
        mock.return_value.__aexit__ = AsyncMock()
        yield mock_instance