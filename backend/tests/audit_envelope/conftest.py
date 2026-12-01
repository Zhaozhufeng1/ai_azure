"""Fixtures for the Unified Audit Envelope tests.

Run from the repo root: `pytest backend/tests/audit_envelope` (stss_shared must be
installed, e.g. `make install`).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

# Same reason as backend/tests/conftest.py: no FastAPI/HTTPX instrumentation in tests.
os.environ.setdefault("OTEL_SDK_DISABLED", "true")

# The curator is a script directory, not a package.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "audit_envelope" / "curator"))


@pytest.fixture
def agent_env() -> Any:
    """Minimal settings for create_agent_app (local dev: no tenant, no gateway token)."""
    from stss_shared.config import get_settings

    original = dict(os.environ)
    os.environ.update(
        {
            "AZURE_TENANT_ID": "",
            "AZURE_CLIENT_ID": "",
            "APIM_BASE_URL": "http://test-apim:9000",
            "SERVICE_BUS_CONNECTION_STRING": "",
            "SERVICE_BUS_FULLY_QUALIFIED_NAMESPACE": "",
        }
    )
    get_settings.cache_clear()
    yield
    os.environ.clear()
    os.environ.update(original)
    get_settings.cache_clear()
