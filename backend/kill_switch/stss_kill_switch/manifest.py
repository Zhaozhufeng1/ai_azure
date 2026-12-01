"""Agent manifest: the registry of agents, routes, models and tools the kill switch governs.

The manifest (data/agent_manifest.json) is the authoritative inventory
for containment: a kill may only name an agent, model, tool, APIM outbound
facade or route listed here, so a typo cannot silently "kill" nothing. Its JSON Schema
(data/agent_manifest.schema.json) is generated from these models
(`python -m stss_kill_switch manifest --schema`).
"""

from __future__ import annotations

import json
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .state import WILDCARD, Kill, KillStateError, split_route

SensitivityTier = Literal["Public", "Internal", "Confidential", "Restricted"]
# Mode 1: an inline policy enforcement point (APIM) can stop each call.
# Mode 2: vendor-hosted; containment by identity, vendor admin and network.
GatewayMode = Literal["mode1", "mode2"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RouteEntry(_Model):
    route_id: str = Field(
        description="'<source>:<target>': agent -> agent, agent -> tool, or the agent's "
        "own answer path (direct, e.g. supervisor:general)."
    )
    kind: Literal["delegation", "tool", "direct"]
    description: str = ""
    enforced_at: list[str] = Field(
        description="Policy enforcement points that check this route (see README)."
    )


class AgentEntry(_Model):
    agent_id: str = Field(description="Matches AGENT_ROLE and the Service Bus subscription.")
    display_name: str
    description: str = ""
    owner: str = Field(description="Accountable business/technical owner.")
    runtime: str = Field(description="Where it runs, e.g. 'aca:ca-stsspilot-hr'.")
    identity: str = Field(description="Workload identity (user-assigned managed identity).")
    sensitivity_tier: SensitivityTier
    gateway_mode: GatewayMode
    control_of_record: str = Field(description="The inline PEP that is authoritative for it.")
    models: list[str] = Field(default_factory=list)
    routes: list[RouteEntry] = Field(default_factory=list)
    enforced_at: list[str] = Field(description="Enforcement points for an agent kill.")
    continuity: str = Field(description="Degraded mode / business continuity when killed.")


class ModelEntry(_Model):
    model_id: str = Field(description="Deployment name, as in the APIM /openai path.")
    kind: Literal["chat", "embedding"]
    used_by: list[str]
    fallback: str | None = Field(default=None, description="Approved paired model, if any.")
    enforced_at: list[str]


class ToolEntry(_Model):
    tool_id: str = Field(description="MCP tool name.")
    backend: str
    sensitivity_tier: SensitivityTier
    enforced_at: list[str]


class FacadeEntry(_Model):
    facade_id: str = Field(
        description="APIM outbound facade: the API path (infra/apim_outbound.tf, outbound_apis)."
    )
    backend: str
    callers: list[str] = Field(
        description="Who APIM admits on it (agents by agent_id; jobs and functions by name)."
    )
    enforced_at: list[str] = Field(
        description="apim.outbound: the facade policy checks route '*:<facade_id>'."
    )
    continuity: str = Field(description="What stops, and what keeps working, when it is killed.")


class Manifest(_Model):
    schema_version: Literal["0.1"]
    system: str
    control_of_record: str
    agents: list[AgentEntry]
    models: list[ModelEntry]
    tools: list[ToolEntry]
    facades: list[FacadeEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self) -> Manifest:
        agent_ids = self.agent_ids
        if len(agent_ids) != len(self.agents):
            raise ValueError("Duplicate agent_id")
        for agent in self.agents:
            for model in agent.models:
                if model not in self.model_ids:
                    raise ValueError(f"{agent.agent_id} uses unknown model {model!r}")
            for route in agent.routes:
                source, target = split_route(route.route_id)
                if source != agent.agent_id:
                    raise ValueError(f"Route {route.route_id} listed under {agent.agent_id}")
                if route.kind == "direct":
                    # The agent answers itself: the target names that path and
                    # must not shadow an agent or tool.
                    if target in agent_ids | self.tool_ids:
                        raise ValueError(f"Direct route {route.route_id} shadows an agent or tool")
                    continue
                known = agent_ids if route.kind == "delegation" else self.tool_ids
                if target not in known:
                    raise ValueError(f"Route {route.route_id} targets unknown {route.kind}")
        facade_ids = self.facade_ids
        if len(facade_ids) != len(self.facades):
            raise ValueError("Duplicate facade_id")
        shadowed = facade_ids & (agent_ids | self.tool_ids | self.direct_targets)
        if shadowed:
            raise ValueError(f"Facade {sorted(shadowed)} shadows an agent, tool or direct route")
        kinds = {m.model_id: m.kind for m in self.models}
        for model in self.models:
            if model.fallback is None:
                continue
            if model.fallback == model.model_id or kinds.get(model.fallback) != model.kind:
                raise ValueError(
                    f"{model.model_id} falls back to {model.fallback!r}: "
                    f"not another {model.kind} model in the manifest"
                )
        return self

    @property
    def agent_ids(self) -> set[str]:
        return {a.agent_id for a in self.agents}

    @property
    def model_ids(self) -> set[str]:
        return {m.model_id for m in self.models}

    @property
    def tool_ids(self) -> set[str]:
        return {t.tool_id for t in self.tools}

    @property
    def facade_ids(self) -> set[str]:
        return {f.facade_id for f in self.facades}

    @property
    def route_ids(self) -> set[str]:
        return {r.route_id for a in self.agents for r in a.routes}

    @property
    def direct_targets(self) -> set[str]:
        """Targets of direct routes (an agent's own answer path, e.g. general)."""
        return {
            split_route(r.route_id)[1] for a in self.agents for r in a.routes if r.kind == "direct"
        }

    def validate_kill(self, kill: Kill) -> None:
        """Raise KillStateError unless the kill names something in the manifest."""
        if kill.scope == "global":
            return
        if kill.scope == "agent" and kill.target not in self.agent_ids:
            raise KillStateError(f"Unknown agent {kill.target!r}; known: {sorted(self.agent_ids)}")
        if kill.scope == "model" and kill.target not in self.model_ids:
            raise KillStateError(f"Unknown model {kill.target!r}; known: {sorted(self.model_ids)}")
        if kill.scope == "route":
            source, target = split_route(kill.target)
            if source != WILDCARD and source not in self.agent_ids:
                raise KillStateError(f"Unknown route source {source!r}")
            if target != WILDCARD and target not in (
                self.agent_ids | self.tool_ids | self.direct_targets | self.facade_ids
            ):
                raise KillStateError(f"Unknown route target {target!r}")
            if target in self.facade_ids and source != WILDCARD:
                # APIM's facade policy checks the route '*:<facade>' only, so a
                # source-specific kill would be accepted and enforced nowhere.
                raise KillStateError(
                    f"Facade {target!r} is checked in APIM for every caller: use route "
                    f"'*:{target}' (or kill the calling agent)"
                )
            if source == WILDCARD and target == WILDCARD:
                raise KillStateError("Route '*:*' stops everything: use a global kill")


def default_manifest_path() -> Path:
    return Path(str(resources.files("stss_kill_switch") / "data" / "agent_manifest.json"))


def load_manifest(path: str | Path | None = None) -> Manifest:
    with open(path or default_manifest_path(), encoding="utf-8") as f:
        return Manifest.model_validate(json.load(f))


@lru_cache
def get_manifest() -> Manifest:
    return load_manifest()


def manifest_json_schema() -> str:
    return json.dumps(Manifest.model_json_schema(), indent=2) + "\n"
