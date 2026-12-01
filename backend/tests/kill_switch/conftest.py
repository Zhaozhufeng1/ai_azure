"""Fixtures for the kill switch tests.

backend/tests/conftest.py also applies here: it disables telemetry
instrumentation and resets the shared caches before each test. This file
adds the kill switch package (backend/kill_switch, when it is not installed
with `make install`) to sys.path and resets the kill switch between tests.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

KILL_SWITCH = Path(__file__).resolve().parents[2] / "kill_switch"
if str(KILL_SWITCH) not in sys.path:
    sys.path.insert(0, str(KILL_SWITCH))

_KILL_SWITCH_ENV = (
    "KILL_SWITCH_STATE_URL",
    "KILL_SWITCH_TOKEN_SCOPE",
    "KILL_SWITCH_REFRESH_SECONDS",
    "KILL_SWITCH_MAX_STALE_SECONDS",
    "KILL_SWITCH_FAIL_MODE",
    "AGENT_ROLE",
)


@pytest.fixture(autouse=True)
def _fresh_kill_switch(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each test starts with the kill switch unconfigured and no cached instance."""
    from stss_kill_switch.enforcer import get_kill_switch

    for name in _KILL_SWITCH_ENV:
        monkeypatch.delenv(name, raising=False)
    get_kill_switch.cache_clear()
    yield
    get_kill_switch.cache_clear()


@pytest.fixture
def state_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A file-backed kill switch, re-read on every check (refresh 0)."""
    from stss_kill_switch.enforcer import get_kill_switch

    path = tmp_path / "kill-switch.json"
    monkeypatch.setenv("KILL_SWITCH_STATE_URL", f"file://{path}")
    monkeypatch.setenv("KILL_SWITCH_REFRESH_SECONDS", "0")
    get_kill_switch.cache_clear()
    return path


@pytest.fixture
def kill(state_file: Path) -> Callable[..., None]:
    """kill(("agent", "hr"), ("model", "gpt-5-mini"), ...) writes those kills."""

    def write(*kills: tuple[str, str], incident: str = "INC0001", version: int = 1) -> None:
        state: dict[str, Any] = {
            "version": version,
            "updated_at": "2026-11-02T10:00:00+00:00",
            "kills": [
                {"scope": s, "target": t, "reason": "test", "incident_id": incident}
                for s, t in kills
            ],
        }
        state_file.write_text(json.dumps(state), encoding="utf-8")

    return write
