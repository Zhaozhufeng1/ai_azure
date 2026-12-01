"""Automatic containment guardrails (stss_kill_switch.automation), through the real CLI.

The kill-switch job sets KILL_SWITCH_AUTOMATION_ALLOWED; an operator's session
does not. In automation mode the CLI engages only listed kills, never releases,
is idempotent and rate-limits itself, whatever the playbook asks.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from stss_kill_switch.automation import (
    ALLOWED_ENV,
    MAX_PER_HOUR_ENV,
    AutomationPolicy,
    AutomationRefused,
)
from stss_kill_switch.cli import main
from stss_kill_switch.state import Kill, KillState

ALLOWED = "route:*:web_search,agent:research,global:*,agent:supervisor"


@pytest.fixture
def automation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ALLOWED_ENV, ALLOWED)
    monkeypatch.delenv(MAX_PER_HOUR_ENV, raising=False)


def run(path: Path, *args: str) -> int:
    return main(["--file", str(path), *args])


def engage(path: Path, scope: str, target: str, reason: str = "auto: Sentinel rule") -> int:
    return run(path, "engage", scope, target, "--reason", reason, "--incident", "SENTINEL-7")


def state(path: Path) -> KillState:
    return KillState.from_json(path.read_text())


@pytest.mark.usefixtures("automation")
class TestAutomationMode:
    def test_engages_an_allowed_kill(self, tmp_path: Path, capsys) -> None:
        path = tmp_path / "s.json"

        assert engage(path, "route", "*:web_search") == 0

        kill = state(path).get("route", "*:web_search")
        assert kill is not None
        assert kill.incident_id == "SENTINEL-7"
        assert kill.engaged_by.startswith("automation (")

    def test_verify_after_engage(self, tmp_path: Path) -> None:
        path = tmp_path / "s.json"
        assert run(path, "engage", "agent", "research", "--reason", "auto: x", "--verify") == 0

    def test_refuses_a_kill_not_listed(self, tmp_path: Path, capsys) -> None:
        path = tmp_path / "s.json"

        assert engage(path, "agent", "hr") == 2

        assert "not in KILL_SWITCH_AUTOMATION_ALLOWED" in capsys.readouterr().err
        assert not path.exists()

    @pytest.mark.parametrize(
        ("scope", "target", "extra"),
        [("global", "*", ["--confirm-global"]), ("agent", "supervisor", [])],
    )
    def test_never_global_or_supervisor_even_if_listed(
        self, tmp_path: Path, capsys, scope: str, target: str, extra: list[str]
    ) -> None:
        path = tmp_path / "s.json"

        code = run(path, "engage", scope, target, "--reason", "auto: x", *extra)

        assert code == 2
        assert "never engaged automatically" in capsys.readouterr().err
        assert not path.exists()

    @pytest.mark.parametrize("command", [["release", "route", "*:web_search"], ["release-all"]])
    def test_never_releases(self, tmp_path: Path, capsys, command: list[str]) -> None:
        path = tmp_path / "s.json"
        path.write_text(
            KillState().engage(Kill(scope="route", target="*:web_search", reason="r")).to_json()
        )

        assert run(path, *command) == 2

        assert "a human releases kills" in capsys.readouterr().err
        assert state(path).get("route", "*:web_search") is not None

    def test_already_engaged_is_not_rewritten(self, tmp_path: Path, capsys) -> None:
        path = tmp_path / "s.json"
        assert engage(path, "route", "*:web_search") == 0
        version = state(path).version

        assert engage(path, "route", "*:web_search") == 0

        assert state(path).version == version
        assert '"already_engaged"' in capsys.readouterr().out

    def test_reason_must_mark_it_automatic(self, tmp_path: Path, capsys) -> None:
        assert engage(tmp_path / "s.json", "agent", "research", reason="manual") == 2
        assert "must start with 'auto:'" in capsys.readouterr().err

    def test_rate_limited(self, tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(MAX_PER_HOUR_ENV, "1")
        path = tmp_path / "s.json"
        assert engage(path, "route", "*:web_search") == 0

        assert engage(path, "agent", "research") == 2

        assert "automatic kills in the last hour" in capsys.readouterr().err
        assert state(path).get("agent", "research") is None

    def test_status_still_works(self, tmp_path: Path) -> None:
        assert run(tmp_path / "s.json", "status") == 0


class TestOperatorMode:
    """Without the variable (an operator's az login), nothing changes."""

    def test_operator_may_release_and_engage_anything(self, tmp_path: Path) -> None:
        path = tmp_path / "s.json"
        assert run(path, "engage", "agent", "hr", "--reason", "drill") == 0
        assert run(path, "release-all") == 0


class TestPolicy:
    def test_not_automation_without_the_variable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(ALLOWED_ENV, raising=False)
        assert AutomationPolicy.from_env() is None

    def test_empty_allowlist_allows_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ALLOWED_ENV, "")
        policy = AutomationPolicy.from_env()
        assert policy is not None
        with pytest.raises(AutomationRefused):
            policy.check_engage(Kill(scope="agent", target="hr", reason="auto: x"), KillState())

    def test_only_recent_automatic_kills_count(self) -> None:
        now = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)
        old = (now - timedelta(hours=2)).isoformat()
        manual = now.isoformat()
        current = KillState(
            kills=(
                Kill(scope="agent", target="hr", reason="auto: old", engaged_at=old),
                Kill(scope="model", target="gpt-5-mini", reason="drill", engaged_at=manual),
            )
        )
        policy = AutomationPolicy(allowed=frozenset({("agent", "research")}), max_per_hour=1)

        kill = Kill(scope="agent", target="research", reason="auto: new")
        assert policy.check_engage(kill, current, now=now) is True
