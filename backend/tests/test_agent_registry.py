"""Tests for the agent registry: infra/agents.yaml and stss_shared/registry.py.

infra/agents.yaml is the one place an agent is defined. Terraform builds
AGENT_LABEL_POLICY, AGENT_REGISTRY, the agent container apps, the specialists'
user groups and Service Bus subscriptions from it (infra/main.tf). These tests
check the file itself, rebuild the two JSON settings the way Terraform does and
compare them with the backend's local-dev defaults (config.py), so the defaults
cannot drift from the registry. They also render the GET /governance/agents
policy (modules/kill_switch) with the registry, as Terraform does.
"""

from __future__ import annotations

import base64
import json
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest
import yaml
from stss_shared import registry
from stss_shared.labels import EXTERNAL, INTERNAL, LEVELS

REPO = Path(__file__).resolve().parents[2]
REGISTRY_FILE = REPO / "infra" / "agents.yaml"
KILL_SWITCH = REPO / "infra" / "modules" / "kill_switch"
AGENTS_POLICY = KILL_SWITCH / "policies" / "governance_agents.xml"
GOVERNANCE_POLICY = KILL_SWITCH / "policies" / "governance.xml"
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


def _catalog(data: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """local.agent_catalog (GET /governance/agents) as infra/main.tf builds it."""
    out: dict[str, Any] = {}
    for name, a in data.items():
        entry = {
            "kind": a["kind"],
            "display_name": a["display_name"],
            "description": a["description"],
            "owner": a["owner"],
        }
        if "labels" in a:
            entry["labels"] = a["labels"]
        if "user_group" in a:
            entry["user_group"] = a["user_group"]["display_name"]
        out[name] = entry
    return out


def _runtime_registry(data: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """AGENT_REGISTRY as infra/main.tf builds it."""
    out: dict[str, Any] = {}
    for name, a in data.items():
        entry = {
            "kind": a["kind"],
            "display_name": a["display_name"],
            "description": a["description"],
            "owner": a["owner"],
        }
        if "route" in a:
            entry["route"] = a["route"].strip()
        if a.get("route_fallback"):
            entry["route_fallback"] = True
        out[name] = entry
    return out


@pytest.fixture(autouse=True)
def _env(clean_env: None) -> None:  # noqa: ARG001
    from stss_shared.config import get_settings

    get_settings.cache_clear()
    registry.reset_cache()


def _set_registry(value: Any) -> None:
    from stss_shared.config import get_settings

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
        from stss_shared.config import get_settings

        assert json.loads(get_settings().agent_label_policy) == _label_policy(_load())

    def test_agent_registry(self) -> None:
        from stss_shared.config import get_settings

        assert json.loads(get_settings().agent_registry) == _runtime_registry(_load())

    def test_delegation_policy_lists_the_specialists(self) -> None:
        from stss_shared.config import get_settings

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


def _render_agents_policy() -> str:
    """templatefile() of governance_agents.xml with the real registry."""
    text = AGENTS_POLICY.read_text()
    b64 = base64.b64encode(json.dumps(_catalog(_load())).encode()).decode()
    text = text.replace("${registry_b64}", b64)
    text = text.replace("${platform_access_fragment}", "stss-platform-access")
    assert "${" not in text.replace("$${", ""), "unrendered template variable"
    assert "%{" not in text, "unexpected template directive"
    return text.replace("$${", "${")


class TestGovernanceAgentsPolicy:
    """GET /governance/agents (modules/kill_switch): the registry plus live status.

    The C# cannot run here; these checks catch what would only show on apply
    or in production: malformed XML, a broken embedded registry, a missing
    token check, or the API policy (which answers with the kill switch state)
    running instead of this one.
    """

    def test_renders_to_well_formed_xml(self) -> None:
        assert ET.fromstring(_render_agents_policy()).tag == "policies"

    def test_embedded_registry_round_trips(self) -> None:
        body = ET.fromstring(_render_agents_policy()).find(".//return-response/set-body")
        assert body is not None and body.text
        match = re.search(r'FromBase64String\("([A-Za-z0-9+/=]+)"\)', body.text)
        assert match, "the registry is embedded as base64"
        catalog = json.loads(base64.b64decode(match.group(1)))
        assert set(catalog) == set(_load())
        assert catalog["hr"]["owner"] and catalog["hr"]["user_group"]
        assert "route" not in catalog["research"], "router hints stay internal"

    def test_validates_the_same_token_as_the_kill_switch_endpoint(self) -> None:
        def audiences(root: ET.Element) -> list[str]:
            jwt = root.find(".//validate-jwt")
            assert jwt is not None
            assert jwt.get("failed-validation-httpcode") == "401"
            return [a.text or "" for a in jwt.findall("audiences/audience")]

        mine = ET.fromstring(_render_agents_policy())
        theirs = ET.parse(GOVERNANCE_POLICY).getroot()
        assert audiences(mine) == audiences(theirs)

    def test_skips_the_api_policy_in_inbound_only(self) -> None:
        """The API policy returns the kill switch state for every request."""
        root = ET.fromstring(_render_agents_policy())
        inbound = root.find("inbound")
        assert inbound is not None and inbound.find("base") is None
        for section in ("backend", "outbound", "on-error"):
            element = root.find(section)
            assert element is not None and element.find("base") is not None, section

    def test_stays_readable_while_everything_is_killed(self) -> None:
        """Only the platform access gate: never the kill switch fragment."""
        root = ET.fromstring(_render_agents_policy())
        fragments = [f.get("fragment-id") for f in root.iter("include-fragment")]
        assert fragments == ["stss-platform-access"]

    def test_uses_only_named_values_that_exist(self) -> None:
        used = set(re.findall(r"\{\{([a-z0-9-]+)\}\}", _render_agents_policy()))
        assert used == {"tenant-id", "agents-app-client-id", "kill-switch-state"}

    def test_reports_every_status_and_scope(self) -> None:
        body = ET.fromstring(_render_agents_policy()).find(".//return-response/set-body")
        assert body is not None and body.text
        for status in ("active", "restricted", "blocked"):
            assert f'"{status}"' in body.text
        for scope in ("global", "agent", "route", "model"):
            assert f'scope == "{scope}"' in body.text
        assert "engaged_by" not in body.text, "no personal names in the response"

    def test_terraform_wires_the_operation_to_this_policy(self) -> None:
        main_tf = (KILL_SWITCH / "main.tf").read_text()
        assert 'url_template        = "/agents"' in main_tf
        assert "policies/governance_agents.xml" in main_tf
        assert re.search(r"registry_b64\s+= base64encode\(var\.agent_catalog\)", main_tf)


class TestAgentCard:
    """/.well-known/agent-card.json: A2A card fields, filled from the registry."""

    def _card(self) -> Any:
        from stss_shared.a2a import AgentCard, AgentSkill

        return AgentCard(
            name="specialist-hr",
            description="Written in code.",
            url="/",
            skills=[AgentSkill(id="hr-qa", name="HR Q&A", description="Grounded HR answers.")],
        )

    def test_registered_agent_gets_registry_description_and_owner(self) -> None:
        from stss_shared.a2a import registry_card

        card = registry_card(self._card(), "hr").model_dump()
        entry = _load()["hr"]
        assert card["description"] == entry["description"]
        assert card["provider"] == {"organization": entry["owner"], "url": ""}
        assert card["name"] == "specialist-hr", "the name (telemetry, kill switch) is kept"

    def test_unregistered_agent_keeps_its_card(self) -> None:
        from stss_shared.a2a import registry_card

        card = registry_card(self._card(), "specialist-hr").model_dump()
        assert card["description"] == "Written in code."
        assert card["provider"] is None

    def test_a2a_card_fields(self) -> None:
        card = self._card().model_dump()
        assert card["capabilities"] == {"streaming": False, "pushNotifications": False}
        assert card["defaultInputModes"] == ["text/plain"]
        assert card["defaultOutputModes"] == ["text/plain"]
        assert card["skills"][0]["tags"] == []
        # The transport is the platform's own, not A2A JSON-RPC: nothing claims it.
        assert "protocolVersion" not in card and "preferredTransport" not in card

    def test_served_by_the_agent_app(self) -> None:
        from fastapi.testclient import TestClient
        from stss_kill_switch.enforcer import get_kill_switch
        from stss_shared.agent_app import create_agent_app

        # this_agent() reads AGENT_ROLE through the cached kill switch.
        os.environ["AGENT_ROLE"] = "hr"
        get_kill_switch.cache_clear()
        try:
            with TestClient(create_agent_app(self._card())) as client:
                data = client.get("/.well-known/agent-card.json").json()
        finally:
            get_kill_switch.cache_clear()
        assert data["description"] == _load()["hr"]["description"]
        assert data["provider"]["organization"] == _load()["hr"]["owner"]


API_CENTER = REPO / "infra" / "modules" / "api_center" / "main.tf"
API_CENTER_NAME = re.compile(r"^[a-zA-Z0-9-]{3,90}$")


class TestApiCenterCatalog:
    """infra/modules/api_center registers every agent; the entries must fit its limits."""

    def test_entries_fit_api_center_limits(self) -> None:
        for name, entry in _load().items():
            assert API_CENTER_NAME.match(f"agent-{name}"), name
            assert len(entry["display_name"]) <= 50, f"{name}: title over 50 characters"
            assert len(entry["description"]) <= 200, f"{name}: summary over 200 characters"
            assert len(entry["owner"]) <= 100, f"{name}: contact name over 100 characters"
            description = (
                f'STSS agent "{name}" ({entry["kind"]}), owned by {entry["owner"]}. Defined in '
                "infra/agents.yaml; live kill switch status at GET /governance/agents."
            )
            assert len(description) <= 1000, name

    def test_metadata_enums_cover_the_registry_values(self) -> None:
        """API Center rejects a custom property outside its schema's enum."""
        module = API_CENTER.read_text()
        values = set()
        for entry in _load().values():
            values.add(entry["kind"])
            labels = entry.get("labels") or {}
            values.update(labels.get(k) for k in ("default", "max", "egress") if k in labels)
        for value in values:
            assert f'"{value}"' in module, f"{value} missing from the metadata schemas"

    def test_choice_schemas_use_one_of_const(self) -> None:
        """API Center rejects `enum` ("Invalid metadata schema"); choices are oneOf/const."""
        module = API_CENTER.read_text()
        assert "oneOf = [for v in each.value.enum : { const = v" in module
        assert "jsonencode(each.value)" not in module, "the raw enum would be sent"

    def test_names_are_valid_api_center_names(self) -> None:
        module = API_CENTER.read_text()
        for name in re.findall(r'^    "([a-z-]+)" = \{', module, re.M):
            assert API_CENTER_NAME.match(name), name
        assert 'name      = "version-1"' in module

    def test_root_wires_the_registry_and_governance_url(self) -> None:
        main_tf = (REPO / "infra" / "main.tf").read_text()
        assert 'source = "./modules/api_center"' in main_tf
        assert "agents                = local.registry" in main_tf
        assert '"${module.apim.gateway_url}/governance/agents"' in main_tf


CALLS = ("openai", "mcp", "content_safety")
IDENTITY_TF = REPO / "infra" / "modules" / "identity" / "main.tf"


class TestAgentCalls:
    """calls: what each agent's identity may call (modules/identity grants exactly these)."""

    def test_every_agent_declares_known_calls(self) -> None:
        for name, entry in _load().items():
            if entry["kind"] == "tool":
                assert "calls" not in entry, f"{name}: a tool has no calls"
                continue
            calls = entry.get("calls")
            assert isinstance(calls, list) and calls, f"{name}: calls must list what it uses"
            assert set(calls) <= set(CALLS), f"{name}: unknown calls {set(calls) - set(CALLS)}"
            assert len(calls) == len(set(calls)), f"{name}: a call is listed twice"

    def test_at_most_20_agents_call_mcp(self) -> None:
        """One federated credential each on the agents app; Entra allows 20."""
        assert sum("mcp" in e.get("calls", []) for e in _load().values()) <= 20

    def test_the_code_uses_what_it_declares(self) -> None:
        """Least privilege: each agent declares what its code calls, no more.

        The supervisor runs on the LLM, moderates (intake, replies, answer,
        summaries) and exchanges the user's token for MCP (fan_out). The
        specialists only run on the LLM: they call MCP with the sealed token on
        the message and never moderate.
        """
        for name, entry in _load().items():
            if entry["kind"] == "supervisor":
                assert set(entry["calls"]) == set(CALLS), name
            elif entry["kind"] == "specialist":
                assert entry["calls"] == ["openai"], name

    def test_specialists_neither_exchange_nor_moderate(self) -> None:
        """Keeps the specialists' calls honest: no OBO or Content Safety in their code."""
        for name, entry in _load().items():
            if entry["kind"] != "specialist":
                continue
            source = (REPO / "backend" / "agents" / f"specialist_{name}" / "app.py").read_text()
            for marker in ("exchange_token", "moderate_text", "target_agent="):
                assert marker not in source, f"{name} uses {marker}: add it to its calls"

    def test_terraform_grants_only_declared_calls(self) -> None:
        identity = IDENTITY_TF.read_text()
        for resource, call in (
            ('"azuread_app_role_assignment" "agent_role"', "openai"),
            ('"azuread_application_federated_identity_credential" "agent_obo"', "mcp"),
            ('"azurerm_role_assignment" "agent_content_safety"', "content_safety"),
        ):
            block = identity[identity.index(resource) :]
            block = block[: block.index("\n}\n")]
            assert f'contains(lookup(var.agent_calls, k, []), "{call}")' in block, resource
        validation = identity[identity.index('variable "agent_calls"') :]
        for call in CALLS:
            assert f'"{call}"' in validation[: validation.index("\n}\n")]

    def test_every_agent_reads_the_kill_switch(self) -> None:
        identity = IDENTITY_TF.read_text()
        block = identity[
            identity.index('"azuread_app_role_assignment" "agent_kill_switch_reader"') :
        ]
        assert "for_each = var.agent_principal_ids" in block[: block.index("\n}\n")]

    def test_root_passes_the_calls(self) -> None:
        main_tf = (REPO / "infra" / "main.tf").read_text()
        assert "agent_calls            = local.agent_calls" in main_tf
