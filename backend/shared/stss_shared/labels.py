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
  AGENT_LABEL_POLICY          JSON: agent -> {"default", "max", "group",
                              "accepts", "egress"} (the agent registry, plan
                              1.3). An agent missing from the map, or a field
                              missing from an entry, fails closed: default
                              "confidential", max "restricted" (labelling its
                              output), group = its name, accepts only its own
                              group, egress "external" (receives general
                              pieces only).

The rule (plan 1.4, `may_receive`): a piece may go to a destination if the
caller is currently in every group of the piece, the piece's source group is
accepted by the destination (or the piece is general), and the piece's
sensitivity is within the destination's maximum (external egress: general
only). The piece's owner is checked by the store: only the caller's partition
is ever read.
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

INTERNAL = "internal"
EXTERNAL = "external"

# The supervisor's aggregation: inside the tenant, answers this user only, so
# it may use every piece the user can currently see (plan 1.4).
AGGREGATION = "supervisor"
# The user's own prompts. A prompt carries the labels of its turn (the
# context its rewrite drew on and the replies it got), which may mix agent
# groups: so a prompt that is not general goes to the aggregation only. Each
# agent still sees the questions it was asked (on its own reply pieces).
USER = "user"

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


@dataclass(frozen=True)
class Destination:
    """Where context may be sent: an agent's registry attributes (plan 1.3)."""

    name: str
    group: str
    accepts: tuple[str, ...]
    egress: str
    max_sensitivity: str

    @property
    def external(self) -> bool:
        return self.egress != INTERNAL


def destination(agent: str) -> Destination:
    """The registry entry of `agent` as a destination (fail closed when unknown)."""
    if agent == AGGREGATION:
        return Destination(AGGREGATION, AGGREGATION, ("*",), INTERNAL, RESTRICTED)
    entry = _agent_policy().get(agent, {})
    accepts = entry.get("accepts")
    group = str(entry.get("group") or agent)
    return Destination(
        name=agent,
        group=group,
        accepts=tuple(str(a) for a in accepts) if isinstance(accepts, list) else (group,),
        egress=INTERNAL if entry.get("egress") == INTERNAL else EXTERNAL,
        max_sensitivity=str(entry.get("max", _UNKNOWN_AGENT["max"])),
    )


def group_of(agent: str) -> str:
    """The agent group of a piece's source agent."""
    if agent in (AGGREGATION, USER):
        return agent
    return destination(agent).group


def may_send(piece: Labels, dest: Destination) -> bool:
    """`piece`'s sensitivity is within what `dest` may receive."""
    ceiling = GENERAL if dest.external else dest.max_sensitivity
    return _level(piece.sensitivity) <= _level(ceiling) and piece.sensitivity in LEVELS


def may_receive(piece: Labels, dest: Destination, caller_groups: Iterable[str]) -> bool:
    """The rule (plan 1.4): may `piece`, the caller's own, go to `dest` now?"""
    current = set(caller_groups or [])
    if not set(piece.document_groups) <= current:
        return False  # access checked now, not when the piece was saved
    if not may_send(piece, dest):
        return False
    if piece.sensitivity == GENERAL:
        return True
    return "*" in dest.accepts or group_of(piece.source_agent) in dest.accepts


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
