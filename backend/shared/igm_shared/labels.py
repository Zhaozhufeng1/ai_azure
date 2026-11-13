"""Labels on stored conversation pieces (plan: docs/plans/conversation-history-and-memory.md).

Every piece that may be reused later (a specialist's reply to one turn, and in
later phases summaries and memory items) carries:

  source_agent     the agent that produced it (from the verified reply source)
  document_groups  Entra object IDs of the access groups of the documents it
                   was built from (reported by the MCP ai_search tool;
                   `public` documents add nothing)
  sensitivity      general < confidential < restricted: the highest of its
                   document groups' sensitivities, else the agent's default

Labels are set by the platform, never chosen by an agent's own text. A reply
that should report its documents but does not (document_groups is None) gets
the agent's maximum sensitivity: fail closed.

A text built from several pieces (the combined answer) carries the union of
their document groups and the highest sensitivity (`combine`).

Configuration (Terraform):
  DOCUMENT_GROUP_SENSITIVITY  JSON: group object ID -> sensitivity. A group
                              missing from the map is "confidential".
  AGENT_LABEL_POLICY          JSON: agent -> {"default": ..., "max": ...}.
                              An agent missing from the map is
                              default "confidential", max "restricted".
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from .config import get_settings

logger = logging.getLogger(__name__)

GENERAL = "general"
CONFIDENTIAL = "confidential"
RESTRICTED = "restricted"
LEVELS = (GENERAL, CONFIDENTIAL, RESTRICTED)

# The ACL value of documents every signed-in user may read (ingestion).
PUBLIC_GROUP = "public"

_UNKNOWN_AGENT = {"default": CONFIDENTIAL, "max": RESTRICTED}


@dataclass(frozen=True)
class Labels:
    source_agent: str
    document_groups: tuple[str, ...] = field(default_factory=tuple)
    sensitivity: str = GENERAL

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_agent": self.source_agent,
            "document_groups": list(self.document_groups),
            "sensitivity": self.sensitivity,
        }


def _level(value: str) -> int:
    return LEVELS.index(value) if value in LEVELS else LEVELS.index(RESTRICTED)


def highest(values: Iterable[str]) -> str:
    """The most sensitive of `values` (general when empty). Unknown = restricted."""
    result = GENERAL
    for value in values:
        if _level(value) > _level(result):
            result = value if value in LEVELS else RESTRICTED
    return result


def _json_map(raw: str, name: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.error("%s is not valid JSON; using defaults", name)
        return {}
    return data if isinstance(data, dict) else {}


@lru_cache(maxsize=1)
def _group_sensitivity() -> dict[str, str]:
    return {
        str(k): str(v)
        for k, v in _json_map(
            get_settings().document_group_sensitivity, "DOCUMENT_GROUP_SENSITIVITY"
        ).items()
    }


@lru_cache(maxsize=1)
def _agent_policy() -> dict[str, dict[str, str]]:
    policy = _json_map(get_settings().agent_label_policy, "AGENT_LABEL_POLICY")
    return {str(k): v for k, v in policy.items() if isinstance(v, dict)}


def reset_cache() -> None:
    """Forget the cached configuration (tests)."""
    _group_sensitivity.cache_clear()
    _agent_policy.cache_clear()


def agent_policy(agent: str) -> dict[str, str]:
    entry = _agent_policy().get(agent, {})
    return {
        "default": str(entry.get("default", _UNKNOWN_AGENT["default"])),
        "max": str(entry.get("max", _UNKNOWN_AGENT["max"])),
    }


def label_reply(agent: str, document_groups: Iterable[str] | None) -> Labels:
    """Labels of one specialist's reply.

    `document_groups` is what the search tool reported for the documents the
    reply used (None = not reported: fail closed to the agent's maximum).
    """
    policy = agent_policy(agent)
    if document_groups is None:
        return Labels(source_agent=agent, sensitivity=policy["max"])
    groups = tuple(sorted({str(g) for g in document_groups if g and g != PUBLIC_GROUP}))
    sensitivity = highest(
        [policy["default"], *(_group_sensitivity().get(g, CONFIDENTIAL) for g in groups)]
    )
    return Labels(source_agent=agent, document_groups=groups, sensitivity=sensitivity)


def combine(source_agent: str, pieces: Iterable[Labels]) -> Labels:
    """Labels of a text built from `pieces`: union of groups, highest sensitivity."""
    items = list(pieces)
    groups = tuple(sorted({g for p in items for g in p.document_groups}))
    return Labels(
        source_agent=source_agent,
        document_groups=groups,
        sensitivity=highest(p.sensitivity for p in items),
    )
