"""The agent registry at runtime: which agents exist and how they are routed to.

The registry is defined once, in infra/agents.yaml. Terraform passes the parts
the agents need at runtime as AGENT_REGISTRY, a JSON map of agent name ->

  kind            "supervisor" | "specialist" | "tool"
  display_name    how users see it ("HR assistant")
  description     what it does
  owner           who is accountable for it
  route           (specialist) when the supervisor's router picks it
  route_fallback  (specialist) picked over the supervisor's own general
                  answer when the router is unsure

The sensitivity policy of each agent is not here: it is AGENT_LABEL_POLICY
(labels.py), built by Terraform from the same file.

An unreadable AGENT_REGISTRY is logged and treated as empty: no specialists,
so the supervisor delegates nothing (fail closed). The local-dev default in
config.py mirrors infra/agents.yaml (backend/tests/test_agent_registry.py).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from .config import get_settings

logger = logging.getLogger(__name__)

SUPERVISOR = "supervisor"
SPECIALIST = "specialist"
TOOL = "tool"
KINDS = (SUPERVISOR, SPECIALIST, TOOL)


@dataclass(frozen=True)
class AgentEntry:
    name: str
    kind: str
    display_name: str
    description: str
    owner: str = ""
    route: str = ""
    route_fallback: bool = False


def _entry(name: str, raw: Any) -> AgentEntry | None:
    if not isinstance(raw, dict) or raw.get("kind") not in KINDS:
        logger.error("AGENT_REGISTRY: ignoring %r (not an object with a known kind)", name)
        return None
    return AgentEntry(
        name=name,
        kind=str(raw["kind"]),
        display_name=str(raw.get("display_name") or name),
        description=str(raw.get("description") or ""),
        owner=str(raw.get("owner") or ""),
        route=str(raw.get("route") or ""),
        route_fallback=bool(raw.get("route_fallback", False)),
    )


@lru_cache(maxsize=1)
def _registry() -> dict[str, AgentEntry]:
    raw = get_settings().agent_registry
    try:
        data = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        logger.error("AGENT_REGISTRY is not valid JSON; no agents registered")
        return {}
    if not isinstance(data, dict):
        logger.error("AGENT_REGISTRY is not a JSON object; no agents registered")
        return {}
    entries = (_entry(str(name), value) for name, value in data.items())
    return {e.name: e for e in entries if e is not None}


def reset_cache() -> None:
    """Forget the cached registry (tests)."""
    _registry.cache_clear()


def agents() -> dict[str, AgentEntry]:
    """Every registered agent, by name."""
    return dict(_registry())


def get(name: str) -> AgentEntry | None:
    return _registry().get(name)


def specialists() -> tuple[str, ...]:
    """Names of the specialists, sorted (the order the supervisor fans out in)."""
    return tuple(sorted(n for n, e in _registry().items() if e.kind == SPECIALIST))


def display_name(name: str) -> str:
    """How users see an agent; its name if it is not registered."""
    entry = _registry().get(name)
    return entry.display_name if entry else name
