"""In-process enforcement: polling, caching, fail closed, evidence events."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from stss_kill_switch.enforcer import (
    STATE_UNAVAILABLE,
    KillSwitch,
    KillSwitchEngaged,
    KillSwitchSettings,
    get_kill_switch,
)
from stss_kill_switch.guards import enforce, enforce_http, this_agent

STATE = {
    "version": 3,
    "updated_at": "2026-11-02T10:00:00+00:00",
    "kills": [{"scope": "agent", "target": "hr", "incident_id": "INC7"}],
}


def http_switch(
    handler: Callable[[httpx.Request], httpx.Response], **settings: object
) -> KillSwitch:
    """A KillSwitch reading https://apim/... through a mock transport."""
    real = httpx.AsyncClient
    switch = KillSwitch(
        KillSwitchSettings(state_url="https://apim/governance/kill-switch", **settings)  # type: ignore[arg-type]
    )
    patcher = patch(
        "stss_kill_switch.enforcer.httpx.AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    patcher.start()
    return switch


@pytest.fixture(autouse=True)
def _stop_patches() -> object:
    yield
    patch.stopall()


class TestDisabled:
    @pytest.mark.asyncio
    async def test_no_url_kills_nothing(self) -> None:
        switch = get_kill_switch()
        assert not switch.enabled
        await switch.check(agent="hr", route="hr:ai_search", model="gpt-5-mini")

    @pytest.mark.asyncio
    async def test_missing_file_is_empty_state(self, state_file: Path) -> None:
        assert not state_file.exists()
        await get_kill_switch().check(agent="hr")


class TestFileState:
    @pytest.mark.asyncio
    async def test_killed_agent(self, kill: Callable[..., None]) -> None:
        kill(("agent", "hr"))
        with pytest.raises(KillSwitchEngaged, match=r"agent:hr, incident INC0001") as exc:
            await get_kill_switch().check(agent="hr", point="test")
        assert exc.value.point == "test"
        await get_kill_switch().check(agent="research")

    @pytest.mark.asyncio
    async def test_release_takes_effect(self, kill: Callable[..., None]) -> None:
        kill(("model", "gpt-5-mini"))
        with pytest.raises(KillSwitchEngaged):
            await get_kill_switch().check(model="gpt-5-mini")
        kill(version=2)
        await get_kill_switch().check(model="gpt-5-mini")


class TestHttpState:
    @pytest.mark.asyncio
    async def test_reads_state_with_managed_identity_token(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=STATE)

        switch = http_switch(handler, token_scope="api://stss-pilot-agents/.default")
        with patch("stss_shared.azure_auth.azure_token", AsyncMock(return_value="mi-token")) as tok:
            with pytest.raises(KillSwitchEngaged):
                await switch.check(agent="hr")
        tok.assert_awaited_once_with("api://stss-pilot-agents/.default")
        assert seen[0].headers["Authorization"] == "Bearer mi-token"

    @pytest.mark.asyncio
    async def test_cached_for_refresh_interval(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(200, json=STATE)

        switch = http_switch(handler, refresh_seconds=60)
        for _ in range(5):
            await switch.check(agent="research")
        assert calls == 1

    @pytest.mark.asyncio
    async def test_last_good_state_used_while_fresh(self) -> None:
        responses = [httpx.Response(200, json=STATE), httpx.Response(500)]

        switch = http_switch(lambda r: responses.pop(0), refresh_seconds=0, max_stale_seconds=60)
        await switch.check(agent="research")
        # The read fails, but the last good copy (hr killed only) is still fresh.
        await switch.check(agent="research")
        with pytest.raises(KillSwitchEngaged, match="agent:hr"):
            await switch.check(agent="hr")

    @pytest.mark.asyncio
    async def test_fails_closed_when_stale(self) -> None:
        responses = [httpx.Response(200, json=STATE)] + [httpx.Response(503)] * 3
        switch = http_switch(lambda r: responses.pop(0), refresh_seconds=0, max_stale_seconds=0)
        await switch.check(agent="research")
        with pytest.raises(KillSwitchEngaged) as exc:
            await switch.check(agent="research")
        assert exc.value.kill == STATE_UNAVAILABLE

    @pytest.mark.asyncio
    async def test_fails_closed_when_never_read(self) -> None:
        switch = http_switch(lambda r: httpx.Response(401))
        with pytest.raises(KillSwitchEngaged, match="global"):
            await switch.check()

    @pytest.mark.asyncio
    async def test_invalid_document_fails_closed(self) -> None:
        switch = http_switch(lambda r: httpx.Response(200, json={"kills": "nope"}))
        with pytest.raises(KillSwitchEngaged):
            await switch.check(agent="research")

    @pytest.mark.asyncio
    async def test_fail_open_mode(self) -> None:
        switch = http_switch(lambda r: httpx.Response(500), fail_closed=False)
        await switch.check(agent="hr")

    @pytest.mark.asyncio
    async def test_failed_refresh_not_retried_within_interval(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(500)

        switch = http_switch(handler, refresh_seconds=60)
        for _ in range(3):
            with pytest.raises(KillSwitchEngaged):
                await switch.check()
        assert calls == 1


class TestEvidence:
    @pytest.mark.asyncio
    async def test_state_change_logged_once_per_version(
        self, kill: Callable[..., None], caplog: pytest.LogCaptureFixture, monkeypatch
    ) -> None:
        monkeypatch.setenv("AGENT_ROLE", "hr")
        get_kill_switch.cache_clear()
        kill(("agent", "hr"), ("model", "gpt-5-mini"), version=4)
        with caplog.at_level(logging.INFO, logger="stss.security"):
            for _ in range(3):
                await get_kill_switch().check(agent="research")
        events = [r for r in caplog.records if r.event_type == "kill_switch_state_changed"]
        assert len(events) == 1
        assert events[0].version == "4"
        assert events[0].kills == "agent:hr,model:gpt-5-mini"
        assert events[0].incident_ids == "INC0001"
        assert events[0].enforcing_agent == "hr"
        assert events[0].levelno == logging.WARNING

    @pytest.mark.asyncio
    async def test_blocked_event(
        self, kill: Callable[..., None], caplog: pytest.LogCaptureFixture, monkeypatch
    ) -> None:
        monkeypatch.setenv("AGENT_ROLE", "supervisor")
        get_kill_switch.cache_clear()
        kill(("route", "supervisor:hr"))
        with caplog.at_level(logging.INFO, logger="stss.security"):
            with pytest.raises(KillSwitchEngaged):
                await enforce("fan_out", route="supervisor:hr", caller_oid="user-1")
        [event] = [r for r in caplog.records if r.event_type == "kill_switch_blocked"]
        assert event.enforcement_point == "fan_out"
        assert event.scope == "route"
        assert event.target == "supervisor:hr"
        assert event.caller_oid == "user-1"
        assert event.enforcing_agent == "supervisor"
        assert event.incident_id == "INC0001"


class TestGuards:
    @pytest.mark.asyncio
    async def test_enforce_http_raises_503(self, kill: Callable[..., None]) -> None:
        from fastapi import HTTPException

        kill(("global", "*"), incident="INC42")
        with pytest.raises(HTTPException) as exc:
            await enforce_http("a2a_tasks", agent="supervisor")
        assert exc.value.status_code == 503
        assert exc.value.detail["incident_id"] == "INC42"
        assert exc.value.headers["X-STSS-Kill-Switch"] == "engaged"
        # Scope and reason stay in the logs.
        assert "global" not in str(exc.value.detail)

    def test_this_agent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert this_agent("supervisor") == "supervisor"
        monkeypatch.setenv("AGENT_ROLE", "hr")
        get_kill_switch.cache_clear()
        assert this_agent("supervisor") == "hr"
