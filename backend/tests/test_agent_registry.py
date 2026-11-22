"""Tests for the agent registry: infra/agents.yaml and igm_shared/registry.py.

infra/agents.yaml is the one place an agent is defined. Terraform builds
AGENT_LABEL_POLICY, AGENT_REGISTRY, the agent container apps, the specialists'
user groups and Service Bus subscriptions from it (infra/main.tf). These tests
check the file itself, rebuild the two JSON settings the way Terraform does and
compare them with the backend's local-dev defaults (config.py), so the defaults
cannot drift from the registry.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from igm_shared import registry
from igm_shared.labels import EXTERNAL, INTERNAL, LEVELS

REPO = Path(__file__).resolve().parents[2]
REGISTRY_FILE = REPO / "infra" / "agents.yaml"
KINDS = ("supervisor", "specialist", "tool")
# Names end up in resource names (ca-<prefix>-<name>), Service Bus SQL filters
# and the router's regex: lowercase letters, digits and hyphens only.
NAME = re.compile(r"^[a-z][a-z0-9-]{0,20}$")


def _load() -> dict[str, dict[str, Any]]:
    data = yaml.safe_load(REGISTRY_FILE.read_text())
    assert isinstance(data, dict), "infra/agents.yaml must be a map of agent name -> entry"
    return data


def _label_policy(data: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """AGENT_LABEL_POLICY as infra/main.tf builds it."""
    return {a.get("label_as", name): a["labels"] for name, a in data.items() if "labels" in a}


def _runtime_registry(data: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """AGENT_REGISTRY as infra/main.tf builds it."""
    out: dict[str, Any] = {}
    for name, a in data.items():
        entry = {
            "kind": a["kind"],
            "display_name": a["display_name"],
            "description": a["description"],
        }
        if "route" in a:
            entry["route"] = a["route"].strip()
        if a.get("route_fallback"):
            entry["route_fallback"] = True
        out[name] = entry
    return out


@pytest.fixture(autouse=True)
def _env(clean_env: None) -> None:  # noqa: ARG001
    from igm_shared.config import get_settings

    get_settings.cache_clear()
    registry.reset_cache()


def _set_registry(value: Any) -> None:
    from igm_shared.config import get_settings

    os.environ["AGENT_REGISTRY"] = value if isinstance(value, str) else json.dumps(value)
    get_settings.cache_clear()
    registry.reset_cache()


class TestRegistryFile:
    """infra/agents.yaml follows the rules Terraform and the agents rely on."""

    def test_names_and_kinds(self) -> None:
        data = _load()
        for name, entry in data.items():
            assert NAME.match(name), f"{name}: invalid agent name"
            assert entry.get("kind") in KINDS, f"{name}: kind must be one of {KINDS}"
            for field in ("display_name", "description", "owner"):
                assert str(entry.get(field) or "").strip(), f"{name}: {field} is required"

    def test_exactly_one_supervisor(self) -> None:
        supervisors = [n for n, a in _load().items() if a["kind"] == "supervisor"]
        assert supervisors == ["supervisor"]

    def test_specialists_have_route_labels_and_user_group(self) -> None:
        specialists = {n: a for n, a in _load().items() if a["kind"] == "specialist"}
        assert specialists, "at least one specialist"
        for name, entry in specialists.items():
            assert str(entry.get("route") or "").strip(), f"{name}: route is required"
            assert "labels" in entry, f"{name}: labels are required"
            group = entry.get("user_group") or {}
            assert group.get("display_name") and group.get("description"), (
                f"{name}: user_group needs display_name and description"
            )

    def test_at_most_one_route_fallback(self) -> None:
        fallback = [n for n, a in _load().items() if a.get("route_fallback")]
        assert len(fallback) <= 1
        for name in fallback:
            assert _load()[name]["kind"] == "specialist"

    def test_labels_are_valid(self) -> None:
        for name, entry in _load().items():
            labels = entry.get("labels")
            if labels is None:
                assert entry["kind"] == "tool", f"{name}: only tools may have no labels"
                continue
            assert set(labels) == {"default", "max", "group", "accepts", "egress"}, name
            assert labels["default"] in LEVELS and labels["max"] in LEVELS, name
            assert LEVELS.index(labels["default"]) <= LEVELS.index(labels["max"]), name
            assert labels["egress"] in (INTERNAL, EXTERNAL), name
            assert isinstance(labels["accepts"], list), name
            if labels["egress"] == EXTERNAL:
                assert labels["max"] == LEVELS[0], f"{name}: external egress is general only"

    def test_label_policy_keys_are_unique(self) -> None:
        data = _load()
        keys = [a.get("label_as", n) for n, a in data.items() if "labels" in a]
        assert len(keys) == len(set(keys))

    def test_every_agent_has_code(self) -> None:
        """backend/agents/supervisor/ and backend/agents/specialist_<name>/."""
        for name, entry in _load().items():
            if entry["kind"] == "specialist":
                folder = f"specialist_{name}"
            elif entry["kind"] == "supervisor":
                folder = name
            else:
                continue
            assert (REPO / "backend" / "agents" / folder / "app.py").is_file(), name


class TestBackendDefaultsMatchRegistry:
    """The local-dev defaults in config.py are the registry, not a second copy."""

    def test_agent_label_policy(self) -> None:
        from igm_shared.config import get_settings

        assert json.loads(get_settings().agent_label_policy) == _label_policy(_load())

    def test_agent_registry(self) -> None:
        from igm_shared.config import get_settings

        assert json.loads(get_settings().agent_registry) == _runtime_registry(_load())

    def test_delegation_policy_lists_the_specialists(self) -> None:
        from igm_shared.config import get_settings

        specialists = {n for n, a in _load().items() if a["kind"] == "specialist"}
        assert set(json.loads(get_settings().delegation_policy)) == specialists


class TestRegistryModule:
    def test_default_specialists(self) -> None:
        assert registry.specialists() == ("hr", "research")

    def test_display_name(self) -> None:
        assert registry.display_name("hr") == "HR assistant"
        assert registry.display_name("unknown") == "unknown"

    def test_get(self) -> None:
        entry = registry.get("research")
        assert entry is not None
        assert entry.kind == "specialist"
        assert entry.route_fallback is True
        assert registry.get("mcp").kind == "tool"

    def test_specialists_are_sorted_and_exclude_other_kinds(self) -> None:
        _set_registry(
            {
                "supervisor": {"kind": "supervisor"},
                "zeta": {"kind": "specialist", "route": "z"},
                "alpha": {"kind": "specialist", "route": "a"},
                "mcp": {"kind": "tool"},
            }
        )
        assert registry.specialists() == ("alpha", "zeta")

    @pytest.mark.parametrize("raw", ["not json", "[]", '"text"'])
    def test_unreadable_registry_has_no_specialists(self, raw: str) -> None:
        """Fail closed: nothing to delegate to."""
        _set_registry(raw)
        assert registry.specialists() == ()
        assert registry.agents() == {}

    def test_entries_without_a_known_kind_are_ignored(self) -> None:
        _set_registry({"hr": {"kind": "specialist"}, "odd": {"kind": "robot"}, "bad": "x"})
        assert set(registry.agents()) == {"hr"}


class TestSupervisorRouting:
    """The supervisor's router prompt and parsing come from the registry."""

    def test_router_prompt_lists_every_specialist(self) -> None:
        from agents.supervisor.app import _router_system

        prompt = _router_system()
        assert prompt.startswith(
            "You route a user request. Reply with a comma-separated subset of: "
            "general, hr, research.\n"
        )
        assert "\n- hr: internal company, HR policy" in prompt
        assert "\n- research: complex questions:" in prompt
        assert prompt.endswith(
            "You may choose hr and research together. Use general only on its own. "
            "If unsure between general and research, choose research."
        )

    def test_new_specialist_is_routable(self) -> None:
        from agents.supervisor.app import _assistant_name, _parse_route, _router_system

        data = _runtime_registry(_load())
        data["finance"] = {
            "kind": "specialist",
            "display_name": "finance assistant",
            "description": "Finance questions.",
            "route": "expenses, invoices or budget questions.",
        }
        _set_registry(data)

        prompt = _router_system()
        assert "subset of: general, finance, hr, research." in prompt
        assert "\n- finance: expenses, invoices or budget questions." in prompt
        assert "You may choose finance, hr and research together." in prompt
        assert _parse_route("finance and hr") == ["finance", "hr"]
        assert _assistant_name("finance") == "finance assistant"

    def test_unregistered_specialist_is_not_routable(self) -> None:
        from agents.supervisor.app import _parse_route

        data = _runtime_registry(_load())
        del data["research"]
        _set_registry(data)

        assert _parse_route("research") == ["general"]
        assert _parse_route("hr, research") == ["hr"]
