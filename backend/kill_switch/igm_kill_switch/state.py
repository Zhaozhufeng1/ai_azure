"""Kill switch state: which scopes are stopped, and the matching rules.

The state is one small JSON document:

    {
      "version": 7,
      "updated_at": "2026-11-02T10:15:00+00:00",
      "kills": [
        {"scope": "agent", "target": "hr", "reason": "...", "incident_id": "INC0012345",
         "engaged_by": "ops@contoso.com", "engaged_at": "2026-11-02T10:15:00+00:00"}
      ]
    }

Four scopes (SAE reference architecture):

  global  target "*": every governed call stops.
  agent   target = agent_id ("supervisor", "hr", "research", "mcp"): the agent
          stops serving, calling models or tools, and receiving delegated work.
  route   target = "<source>:<target>", one path between an agent and another
          agent or a tool ("supervisor:hr", "hr:ai_search"). Either side may be
          "*": "*:web_search" stops the tool for every caller.
  model   target = model deployment ("gpt-6-luna"): no agent may call it.

The same document is stored (base64) in the APIM named value
`kill-switch-state`, read inline by the APIM policy fragment and served to the
apps at GET {APIM}/governance/kill-switch. The matching rules here and in
infra/modules/kill_switch/policies/kill_switch_fragment.xml must stay identical.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

SCOPES = ("global", "agent", "route", "model")
WILDCARD = "*"
# APIM named values hold at most 4096 characters (the base64 form is stored).
MAX_ENCODED_LENGTH = 4096
MAX_REASON_LENGTH = 200

_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


class KillStateError(ValueError):
    """A kill or state document is malformed."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _check_name(value: str, what: str, allow_wildcard: bool = False) -> None:
    if allow_wildcard and value == WILDCARD:
        return
    if not _NAME.match(value or ""):
        raise KillStateError(f"Invalid {what}: {value!r}")


def split_route(route: str) -> tuple[str, str]:
    """'supervisor:hr' -> ('supervisor', 'hr')."""
    parts = route.split(":")
    if len(parts) != 2 or not all(parts):
        raise KillStateError(f"Invalid route {route!r}: expected '<source>:<target>'")
    return parts[0], parts[1]


def route_matches(kill_route: str, route: str) -> bool:
    """True if a killed route covers `route`.

    Each side of the killed route matches itself or "*". An unknown source in
    `route` is passed as "*", so it only matches kills whose source is "*".
    """
    kill_source, kill_target = split_route(kill_route)
    source, target = split_route(route)
    return kill_source in (WILDCARD, source) and kill_target in (WILDCARD, target)


@dataclass(frozen=True)
class Kill:
    scope: str
    target: str
    reason: str = ""
    incident_id: str = ""
    engaged_by: str = ""
    engaged_at: str = ""

    def __post_init__(self) -> None:
        if self.scope not in SCOPES:
            raise KillStateError(f"Unknown scope {self.scope!r}; expected one of {SCOPES}")
        if self.scope == "global":
            if self.target != WILDCARD:
                raise KillStateError("A global kill has target '*'")
        elif self.scope == "route":
            source, target = split_route(self.target)
            _check_name(source, "route source", allow_wildcard=True)
            _check_name(target, "route target", allow_wildcard=True)
        else:
            _check_name(self.target, f"{self.scope} target")

    @property
    def key(self) -> tuple[str, str]:
        return (self.scope, self.target)

    @property
    def label(self) -> str:
        return "global" if self.scope == "global" else f"{self.scope}:{self.target}"

    def matches(
        self, *, agent: str | None = None, route: str | None = None, model: str | None = None
    ) -> bool:
        if self.scope == "global":
            return True
        if self.scope == "agent":
            return bool(agent) and agent == self.target
        if self.scope == "model":
            return bool(model) and model == self.target
        return bool(route) and route_matches(self.target, route)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Kill:
        try:
            return cls(
                scope=str(data["scope"]),
                target=str(data["target"]),
                reason=str(data.get("reason", "")),
                incident_id=str(data.get("incident_id", "")),
                engaged_by=str(data.get("engaged_by", "")),
                engaged_at=str(data.get("engaged_at", "")),
            )
        except KeyError as exc:
            raise KillStateError(f"Kill entry is missing {exc}") from exc


@dataclass(frozen=True)
class KillState:
    version: int = 0
    updated_at: str = ""
    kills: tuple[Kill, ...] = field(default_factory=tuple)

    def find(
        self, *, agent: str | None = None, route: str | None = None, model: str | None = None
    ) -> Kill | None:
        """The first kill covering the call, or None. Global kills win."""
        ordered = sorted(self.kills, key=lambda k: SCOPES.index(k.scope))
        for kill in ordered:
            if kill.matches(agent=agent, route=route, model=model):
                return kill
        return None

    def get(self, scope: str, target: str) -> Kill | None:
        return next((k for k in self.kills if k.key == (scope, target)), None)

    def engage(self, kill: Kill) -> KillState:
        """New state with `kill` added (replacing an existing kill of the same scope/target)."""
        if not kill.engaged_at:
            kill = replace(kill, engaged_at=_now())
        kill = replace(kill, reason=kill.reason[:MAX_REASON_LENGTH])
        kills = tuple(k for k in self.kills if k.key != kill.key) + (kill,)
        return KillState(version=self.version + 1, updated_at=_now(), kills=kills)

    def release(self, scope: str, target: str) -> KillState:
        if self.get(scope, target) is None:
            raise KillStateError(f"{scope}:{target} is not engaged")
        kills = tuple(k for k in self.kills if k.key != (scope, target))
        return KillState(version=self.version + 1, updated_at=_now(), kills=kills)

    def release_all(self) -> KillState:
        return KillState(version=self.version + 1, updated_at=_now(), kills=())

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "updated_at": self.updated_at,
            "kills": [asdict(k) for k in self.kills],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"))

    def to_base64(self) -> str:
        """Encoded form stored in the APIM named value (no characters that need XML escaping)."""
        encoded = base64.b64encode(self.to_json().encode("utf-8")).decode("ascii")
        if len(encoded) > MAX_ENCODED_LENGTH:
            raise KillStateError(
                f"State is {len(encoded)} characters encoded; the APIM named value holds "
                f"{MAX_ENCODED_LENGTH}. Release kills or shorten reasons."
            )
        return encoded

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> KillState:
        if not isinstance(data, dict) or not isinstance(data.get("kills", []), list):
            raise KillStateError("State must be an object with a 'kills' list")
        try:
            version = int(data.get("version", 0))
        except (TypeError, ValueError) as exc:
            raise KillStateError(f"Invalid version: {data.get('version')!r}") from exc
        return cls(
            version=version,
            updated_at=str(data.get("updated_at", "")),
            kills=tuple(Kill.from_dict(k) for k in data.get("kills", [])),
        )

    @classmethod
    def from_json(cls, text: str) -> KillState:
        try:
            return cls.from_dict(json.loads(text))
        except json.JSONDecodeError as exc:
            raise KillStateError(f"State is not valid JSON: {exc}") from exc

    @classmethod
    def from_base64(cls, encoded: str) -> KillState:
        try:
            text = base64.b64decode(encoded, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise KillStateError(f"State is not valid base64: {exc}") from exc
        return cls.from_json(text)


EMPTY_STATE = KillState()
