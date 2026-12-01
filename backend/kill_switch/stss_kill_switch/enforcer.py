"""In-process policy enforcement: read the kill switch state and refuse killed calls.

Every service polls the state at KILL_SWITCH_STATE_URL:

  https://<apim>/governance/kill-switch   the APIM named value, served by the
                                          governance API (Entra token for
                                          KILL_SWITCH_TOKEN_SCOPE, the service's
                                          managed identity)
  file:///path/state.json                 local dev and drills
  (empty)                                 disabled: nothing is ever killed

The state is cached for KILL_SWITCH_REFRESH_SECONDS, which bounds how long a
replica keeps serving after a kill (APIM itself enforces immediately). If the
state cannot be read, the last good copy is used for up to
KILL_SWITCH_MAX_STALE_SECONDS; after that (or if it was never read) the
service fails closed with a synthetic global kill, unless
KILL_SWITCH_FAIL_MODE=open. Losing the control is treated like a kill: a
governed agent must not keep running without it.

Each change of state version seen by a replica is logged as the security
event `kill_switch_state_changed`, the replica's evidence that it enforces
that version.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

from .state import EMPTY_STATE, Kill, KillState

logger = logging.getLogger(__name__)

STATE_UNAVAILABLE = Kill(
    scope="global",
    target="*",
    reason="Kill switch state unavailable (fail closed)",
    incident_id="",
    engaged_by="kill-switch",
)


class KillSwitchEngaged(Exception):
    """The call is covered by an engaged kill."""

    def __init__(self, kill: Kill, point: str = "") -> None:
        self.kill = kill
        self.point = point
        incident = f", incident {kill.incident_id}" if kill.incident_id else ""
        super().__init__(f"Disabled by kill switch ({kill.label}{incident})")


@dataclass(frozen=True)
class KillSwitchSettings:
    state_url: str = ""
    token_scope: str = ""
    refresh_seconds: float = 5.0
    max_stale_seconds: float = 60.0
    fail_closed: bool = True
    agent_id: str = ""

    @classmethod
    def from_env(cls) -> KillSwitchSettings:
        env = os.environ.get
        return cls(
            state_url=env("KILL_SWITCH_STATE_URL", ""),
            # e.g. api://stss-pilot-agents/.default: APIM validates the token.
            token_scope=env("KILL_SWITCH_TOKEN_SCOPE", ""),
            refresh_seconds=float(env("KILL_SWITCH_REFRESH_SECONDS", "5")),
            max_stale_seconds=float(env("KILL_SWITCH_MAX_STALE_SECONDS", "60")),
            fail_closed=env("KILL_SWITCH_FAIL_MODE", "closed").lower() != "open",
            # Set by Terraform on every container app (supervisor, hr, research, mcp).
            agent_id=env("AGENT_ROLE", ""),
        )


def read_state_file(path: str | Path) -> KillState:
    """State from a JSON file; a missing file is the empty state."""
    path = Path(path)
    if not path.exists():
        return EMPTY_STATE
    return KillState.from_json(path.read_text(encoding="utf-8"))


class KillSwitch:
    def __init__(self, settings: KillSwitchSettings | None = None) -> None:
        self.settings = settings or KillSwitchSettings.from_env()
        self._state: KillState | None = None
        self._fetched_at = 0.0  # monotonic time of the last successful read
        self._checked_at: float | None = None  # monotonic time of the last attempt
        self._failing = False
        if not self.settings.state_url:
            logger.warning("KILL_SWITCH_STATE_URL not set: kill switch disabled (local dev)")

    @property
    def enabled(self) -> bool:
        return bool(self.settings.state_url)

    async def _fetch(self) -> KillState:
        url = self.settings.state_url
        if url.startswith("file://"):
            return read_state_file(unquote(urlparse(url).path))
        headers = {"Cache-Control": "no-cache"}
        if self.settings.token_scope:
            from stss_shared.azure_auth import azure_token

            headers["Authorization"] = f"Bearer {await azure_token(self.settings.token_scope)}"
        async with httpx.AsyncClient(timeout=3) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            return KillState.from_dict(resp.json())

    async def state(self) -> KillState:
        """Current state, refreshed at most every refresh_seconds."""
        if not self.enabled:
            return EMPTY_STATE
        now = time.monotonic()
        if self._checked_at is not None and now - self._checked_at < self.settings.refresh_seconds:
            return self._current(now)
        self._checked_at = now
        try:
            state = await self._fetch()
        except Exception as exc:  # noqa: BLE001 - any failure to read is "unavailable"
            if not self._failing:
                logger.warning("Kill switch state could not be read: %s", exc)
            self._failing = True
            return self._current(now)
        if self._failing:
            logger.info("Kill switch state readable again (version %s)", state.version)
        self._failing = False
        if self._state is None or state.version != self._state.version:
            _log_state_change(self._state, state, self.settings.agent_id)
        self._state = state
        self._fetched_at = now
        return state

    def _current(self, now: float) -> KillState:
        fresh = self._state is not None and (
            not self._failing or now - self._fetched_at <= self.settings.max_stale_seconds
        )
        if fresh:
            return self._state
        if not self.settings.fail_closed:
            return self._state or EMPTY_STATE
        version = self._state.version if self._state else 0
        return KillState(version=version, kills=(STATE_UNAVAILABLE,))

    async def check(
        self,
        *,
        agent: str | None = None,
        route: str | None = None,
        model: str | None = None,
        point: str = "",
    ) -> None:
        """Raise KillSwitchEngaged if a kill covers the agent, route or model."""
        kill = (await self.state()).find(agent=agent, route=route, model=model)
        if kill is not None:
            raise KillSwitchEngaged(kill, point)


def _log_state_change(old: KillState | None, new: KillState, agent_id: str) -> None:
    from stss_shared.telemetry import security_event

    labels = ",".join(sorted(k.label for k in new.kills))
    incidents = ",".join(sorted({k.incident_id for k in new.kills if k.incident_id}))
    security_event(
        "kill_switch_state_changed",
        f"Enforcing kill switch version {new.version}: {labels or 'nothing killed'}",
        level=logging.WARNING if new.kills else logging.INFO,
        enforcing_agent=agent_id,
        version=new.version,
        previous_version=old.version if old else "",
        kills=labels,
        incident_ids=incidents,
        state_updated_at=new.updated_at,
    )


@lru_cache
def get_kill_switch() -> KillSwitch:
    """The process-wide kill switch (tests call get_kill_switch.cache_clear())."""
    return KillSwitch()
