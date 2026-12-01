"""Agent manifest: loads, matches the code, and gates what may be killed."""

from __future__ import annotations

import json

import pytest
from stss_kill_switch.manifest import (
    Manifest,
    default_manifest_path,
    load_manifest,
    manifest_json_schema,
)
from stss_kill_switch.state import Kill, KillStateError


@pytest.fixture
def manifest() -> Manifest:
    return load_manifest()


def test_packaged_manifest_loads(manifest: Manifest) -> None:
    assert manifest.agent_ids == {"supervisor", "hr", "research", "mcp", "phoenix"}
    assert {"supervisor:hr", "supervisor:research", "hr:ai_search"} <= manifest.route_ids


def test_schema_file_is_current() -> None:
    """The schema file is generated: `python -m stss_kill_switch manifest --schema`."""
    path = default_manifest_path().with_name("agent_manifest.schema.json")
    assert path.read_text(encoding="utf-8") == manifest_json_schema()


def test_tools_match_mcp_server(manifest: Manifest) -> None:
    from mcp_server.tools import ai_search, key_vault, storage_docs, web_search

    names = {t.SCHEMA["name"] for t in (ai_search, key_vault, storage_docs, web_search)}
    assert manifest.tool_ids == names


def test_specialists_match_delegation_policy(manifest: Manifest) -> None:
    from stss_shared.config import Settings

    specialists = set(json.loads(Settings().delegation_policy))
    delegations = {
        r.route_id.split(":")[1]
        for a in manifest.agents
        for r in a.routes
        if a.agent_id == "supervisor" and r.kind == "delegation"
    }
    assert delegations == specialists


def test_general_is_a_direct_route(manifest: Manifest) -> None:
    """The supervisor's own answer path can be killed on its own, like a delegation."""
    assert "general" in manifest.direct_targets
    assert "supervisor:general" in manifest.route_ids


def test_models_match_default_deployments(manifest: Manifest) -> None:
    from stss_shared.config import Settings

    s = Settings()
    # Plus the eval platform's deployments (Terraform aoai_eval_deployment,
    # the LLM judge and Phoenix's fallback; aoai_phoenix_deployment, Phoenix's
    # default): tests/eval/test_runner.py checks the judge's default.
    assert {
        s.chat_deployment,
        s.chat_fallback_deployment,
        s.embedding_deployment,
        s.web_search_agent_model,
        "gpt-5-mini-eval",
        "gpt-6-luna-eval",
    } == manifest.model_ids


def test_phoenix_model_falls_back_to_the_eval_deployment(manifest: Manifest) -> None:
    # The pair APIM's aoai policy falls back between (phoenix_deployment ->
    # eval_deployment).
    phoenix = next(m for m in manifest.models if m.model_id == "gpt-6-luna-eval")
    assert phoenix.fallback == "gpt-5-mini-eval"
    agent = next(a for a in manifest.agents if a.agent_id == "phoenix")
    assert set(agent.models) == {"gpt-6-luna-eval", "gpt-5-mini-eval"}


def test_chat_model_falls_back_to_the_configured_fallback(manifest: Manifest) -> None:
    from stss_shared.config import Settings

    s = Settings()
    primary = next(m for m in manifest.models if m.model_id == s.chat_deployment)
    assert primary.fallback == s.chat_fallback_deployment


@pytest.mark.parametrize("fallback", ["gpt-5-mini", "text-embedding-3-small", "unknown"])
def test_fallback_must_be_another_model_of_the_same_kind(manifest: Manifest, fallback: str) -> None:
    data = manifest.model_dump()
    gpt5 = next(m for m in data["models"] if m["model_id"] == "gpt-5-mini")
    gpt5["fallback"] = fallback
    with pytest.raises(ValueError, match="falls back to"):
        Manifest.model_validate(data)


@pytest.mark.parametrize(
    ("scope", "target"),
    [
        ("global", "*"),
        ("model", "gpt-6-luna"),
        ("agent", "hr"),
        ("model", "gpt-5-mini"),
        ("agent", "phoenix"),
        ("model", "gpt-5-mini-eval"),
        ("model", "gpt-6-luna-eval"),
        ("route", "hr:ai_search"),
        ("route", "*:web_search"),
        ("route", "supervisor:research"),
        ("route", "supervisor:general"),
        ("route", "supervisor:*"),
        ("route", "*:keyvault"),
        ("route", "*:content-safety"),
        ("route", "*:foundry"),
        ("route", "*:mcp"),
    ],
)
def test_known_targets_accepted(manifest: Manifest, scope: str, target: str) -> None:
    manifest.validate_kill(Kill(scope=scope, target=target))


@pytest.mark.parametrize(
    ("scope", "target", "message"),
    [
        ("agent", "payroll", "Unknown agent"),
        ("model", "gpt-4o", "Unknown model"),
        ("route", "hr:sharepoint", "Unknown route target"),
        ("route", "bot:ai_search", "Unknown route source"),
        ("route", "*:*", "global"),
        ("route", "*:cosmos", "Unknown route target"),
        # APIM checks '*:<facade>' only: a source-specific kill would match nothing.
        ("route", "supervisor:keyvault", "every caller"),
        ("route", "mcp:search", "every caller"),
    ],
)
def test_unknown_targets_rejected(
    manifest: Manifest, scope: str, target: str, message: str
) -> None:
    with pytest.raises(KillStateError, match=message):
        manifest.validate_kill(Kill(scope=scope, target=target))


def test_inconsistent_manifest_rejected(manifest: Manifest) -> None:
    data = manifest.model_dump()
    data["agents"][1]["routes"][0]["route_id"] = "hr:sharepoint"
    with pytest.raises(ValueError, match="unknown tool"):
        Manifest.model_validate(data)


def test_direct_route_may_not_shadow_an_agent(manifest: Manifest) -> None:
    data = manifest.model_dump()
    data["agents"][0]["routes"].append(
        {"route_id": "supervisor:hr", "kind": "direct", "enforced_at": ["supervisor.general"]}
    )
    with pytest.raises(ValueError, match="shadows"):
        Manifest.model_validate(data)


def test_unknown_fields_rejected(manifest: Manifest) -> None:
    data = manifest.model_dump()
    data["agents"][0]["sensitivity"] = "High"
    with pytest.raises(ValueError):
        Manifest.model_validate(data)


def test_facades_match_apim_outbound(manifest: Manifest) -> None:
    """Every APIM outbound facade (infra/apim_outbound.tf) can be killed: a facade
    entry, or the agent it fronts (/mcp is the mcp agent)."""
    import re
    from pathlib import Path

    tf = (Path(__file__).resolve().parents[3] / "infra" / "apim_outbound.tf").read_text()
    block = tf[tf.index("outbound_apis = {") : tf.index("outbound_methods")]
    apis = set(re.findall(r"^    ([a-z][a-z-]*) = \{", block, re.MULTILINE))
    assert apis, "no outbound_apis found"
    assert manifest.facade_ids == apis - manifest.agent_ids
    assert apis - manifest.facade_ids <= manifest.agent_ids
    for facade in manifest.facades:
        assert facade.enforced_at == ["apim.outbound"], facade.facade_id


def test_passthrough_policy_checks_the_facade_route() -> None:
    """The route the CLI accepts is the one the facade policy sets."""
    from pathlib import Path

    xml = (
        Path(__file__).resolve().parents[3]
        / "infra"
        / "modules"
        / "apim"
        / "policies"
        / "passthrough.xml"
    ).read_text()
    assert '<set-variable name="ksRoute" value="*:${route}" />' in xml


def test_facade_may_not_shadow_an_agent(manifest: Manifest) -> None:
    data = manifest.model_dump()
    data["facades"].append(
        {
            "facade_id": "hr",
            "backend": "x",
            "callers": [],
            "enforced_at": ["apim.outbound"],
            "continuity": "x",
        }
    )
    with pytest.raises(ValueError, match="shadows"):
        Manifest.model_validate(data)


def test_facade_callers_enforce_agent_kills_at_apim(manifest: Manifest) -> None:
    """An agent that calls a facade is also stopped there (the fragment after the JWT)."""
    callers = {c for f in manifest.facades for c in f.callers} & manifest.agent_ids
    for agent in manifest.agents:
        if agent.agent_id in callers:
            assert "apim.outbound" in agent.enforced_at, agent.agent_id
