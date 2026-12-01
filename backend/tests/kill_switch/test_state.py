"""Kill switch state: scopes, matching rules, encoding (stss_kill_switch.state)."""

from __future__ import annotations

import pytest
from stss_kill_switch.state import (
    MAX_REASON_LENGTH,
    Kill,
    KillState,
    KillStateError,
    route_matches,
)


def state(*kills: tuple[str, str]) -> KillState:
    return KillState(version=1, kills=tuple(Kill(scope=s, target=t) for s, t in kills))


class TestKillValidation:
    @pytest.mark.parametrize(
        ("scope", "target"),
        [
            ("global", "*"),
            ("agent", "hr"),
            ("model", "gpt-5-mini"),
            ("route", "hr:ai_search"),
            ("route", "*:web_search"),
            ("route", "supervisor:*"),
        ],
    )
    def test_valid(self, scope: str, target: str) -> None:
        Kill(scope=scope, target=target)

    @pytest.mark.parametrize(
        ("scope", "target"),
        [
            ("tenant", "x"),
            ("global", "hr"),
            ("agent", "*"),
            ("agent", ""),
            ("agent", "h r"),
            ("route", "hr"),
            ("route", "hr:"),
            ("route", "a:b:c"),
            ("model", "gpt;drop"),
        ],
    )
    def test_invalid(self, scope: str, target: str) -> None:
        with pytest.raises(KillStateError):
            Kill(scope=scope, target=target)


class TestMatching:
    def test_empty_state_kills_nothing(self) -> None:
        assert KillState().find(agent="hr", route="hr:ai_search", model="gpt-5-mini") is None

    def test_global_matches_any_call(self) -> None:
        s = state(("global", "*"))
        assert s.find() is not None
        assert s.find(agent="hr").scope == "global"

    def test_agent(self) -> None:
        s = state(("agent", "hr"))
        assert s.find(agent="hr").label == "agent:hr"
        assert s.find(agent="research") is None
        assert s.find(agent="") is None
        assert s.find(route="supervisor:hr") is None  # a route check alone

    def test_model(self) -> None:
        s = state(("model", "gpt-5-mini"))
        assert s.find(model="gpt-5-mini") is not None
        assert s.find(model="text-embedding-3-small") is None

    def test_exact_route(self) -> None:
        s = state(("route", "hr:ai_search"))
        assert s.find(route="hr:ai_search") is not None
        assert s.find(route="research:ai_search") is None
        # An unknown caller ("*") is not covered by an agent-specific route.
        assert s.find(route="*:ai_search") is None

    def test_wildcard_source_covers_every_caller(self) -> None:
        s = state(("route", "*:web_search"))
        assert s.find(route="research:web_search") is not None
        assert s.find(route="*:web_search") is not None
        assert s.find(route="research:ai_search") is None

    def test_wildcard_target(self) -> None:
        s = state(("route", "supervisor:*"))
        assert s.find(route="supervisor:hr") is not None
        assert s.find(route="hr:ai_search") is None

    def test_route_matches_helper(self) -> None:
        assert route_matches("*:*", "a:b")
        assert not route_matches("a:b", "*:b")

    def test_global_wins_over_narrower_kills(self) -> None:
        s = state(("agent", "hr"), ("global", "*"))
        assert s.find(agent="hr").scope == "global"


class TestTransitions:
    def test_engage_bumps_version_and_stamps_time(self) -> None:
        new = KillState().engage(Kill(scope="agent", target="hr", reason="r"))
        assert new.version == 1
        assert new.updated_at
        assert new.kills[0].engaged_at

    def test_engage_replaces_same_scope_and_target(self) -> None:
        s = KillState().engage(Kill(scope="agent", target="hr", reason="first"))
        s = s.engage(Kill(scope="agent", target="hr", reason="second"))
        assert len(s.kills) == 1
        assert s.kills[0].reason == "second"
        assert s.version == 2

    def test_reason_truncated(self) -> None:
        s = KillState().engage(Kill(scope="agent", target="hr", reason="x" * 1000))
        assert len(s.kills[0].reason) == MAX_REASON_LENGTH

    def test_release(self) -> None:
        s = state(("agent", "hr"), ("model", "gpt-5-mini")).release("agent", "hr")
        assert [k.label for k in s.kills] == ["model:gpt-5-mini"]
        assert s.version == 2

    def test_release_not_engaged(self) -> None:
        with pytest.raises(KillStateError, match="not engaged"):
            KillState().release("agent", "hr")

    def test_release_all(self) -> None:
        s = state(("agent", "hr"), ("global", "*")).release_all()
        assert s.kills == ()
        assert s.version == 2


class TestEncoding:
    def test_base64_round_trip(self) -> None:
        s = KillState().engage(Kill(scope="route", target="*:web_search", incident_id="INC1"))
        assert KillState.from_base64(s.to_base64()) == s

    def test_base64_is_xml_and_csharp_safe(self) -> None:
        s = KillState().engage(Kill(scope="agent", target="hr", reason='<"quoted" & {braces}>'))
        encoded = s.to_base64()
        assert not set(encoded) & set("<>&\"'{}")

    def test_too_large_for_named_value(self) -> None:
        s = KillState()
        for i in range(40):
            s = s.engage(Kill(scope="model", target=f"model-{i}", reason="r" * 150))
        with pytest.raises(KillStateError, match="named value"):
            s.to_base64()

    @pytest.mark.parametrize("bad", ["not base64!", "bm90IGpzb24="])  # second: "not json"
    def test_bad_base64(self, bad: str) -> None:
        with pytest.raises(KillStateError):
            KillState.from_base64(bad)

    @pytest.mark.parametrize(
        "data", [[], {"kills": "x"}, {"kills": [{"scope": "agent"}]}, {"version": "x", "kills": []}]
    )
    def test_bad_documents(self, data: object) -> None:
        with pytest.raises(KillStateError):
            KillState.from_dict(data)  # type: ignore[arg-type]
