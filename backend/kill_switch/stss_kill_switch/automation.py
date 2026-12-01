"""Guardrails for automatic containment (Sentinel -> playbook -> the kill-switch job).

Active only when KILL_SWITCH_AUTOMATION_ALLOWED is set, which the job
caj-<prefix>-kill-switch does (infra/modules/kill_switch_automation). An
operator's `az login` session never sets it, so the CLI behaves as before.

In automation mode the CLI enforces, independently of the playbook (defence in
depth: a misconfigured or compromised playbook still cannot do more):

  - only `engage`, `status` and `verify`: automation never releases a kill;
  - only the kills listed in KILL_SWITCH_AUTOMATION_ALLOWED ("scope:target",
    comma-separated, e.g. "route:*:web_search"); never global and never the
    supervisor agent, even if listed (those stay human decisions);
  - idempotent: a kill that is already engaged is reported, not rewritten;
  - rate-limited: at most KILL_SWITCH_AUTOMATION_MAX_PER_HOUR automatic kills
    (reason starting "auto:") engaged in the last hour (default 3).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .state import Kill, KillState

ALLOWED_ENV = "KILL_SWITCH_AUTOMATION_ALLOWED"
MAX_PER_HOUR_ENV = "KILL_SWITCH_AUTOMATION_MAX_PER_HOUR"
AUTO_REASON_PREFIX = "auto:"
DEFAULT_MAX_PER_HOUR = 3
AUTOMATION_COMMANDS = frozenset({"engage", "status", "verify", "manifest"})
# Never automatic, whatever the allowlist says.
FORBIDDEN = frozenset({("global", "*"), ("agent", "supervisor")})


class AutomationRefused(Exception):
    """The request is outside what automatic containment may do."""


@dataclass(frozen=True)
class AutomationPolicy:
    allowed: frozenset[tuple[str, str]]
    max_per_hour: int = DEFAULT_MAX_PER_HOUR

    @classmethod
    def from_env(cls) -> AutomationPolicy | None:
        """The policy, or None when not running as automation."""
        raw = os.environ.get(ALLOWED_ENV)
        if raw is None:
            return None
        allowed = set()
        for item in raw.split(","):
            item = item.strip()
            if not item:
                continue
            scope, _, target = item.partition(":")
            if scope and target:
                allowed.add((scope, target))
        try:
            max_per_hour = int(os.environ.get(MAX_PER_HOUR_ENV, DEFAULT_MAX_PER_HOUR))
        except ValueError:
            max_per_hour = DEFAULT_MAX_PER_HOUR
        return cls(allowed=frozenset(allowed), max_per_hour=max(max_per_hour, 0))

    def check_command(self, command: str) -> None:
        if command not in AUTOMATION_COMMANDS:
            raise AutomationRefused(
                f"'{command}' is not allowed for automatic containment (a human releases kills)"
            )

    def check_engage(self, kill: Kill, state: KillState, now: datetime | None = None) -> bool:
        """Raise AutomationRefused if not allowed; False if already engaged (nothing to do)."""
        key = (kill.scope, kill.target)
        if key in FORBIDDEN:
            raise AutomationRefused(f"{kill.label} is never engaged automatically")
        if key not in self.allowed:
            raise AutomationRefused(f"{kill.label} is not in {ALLOWED_ENV}")
        if state.get(*key) is not None:
            return False
        if not kill.reason.startswith(AUTO_REASON_PREFIX):
            raise AutomationRefused(
                f"An automatic kill's reason must start with '{AUTO_REASON_PREFIX}'"
            )
        recent = _recent_automatic(state, now or datetime.now(UTC))
        if recent >= self.max_per_hour:
            raise AutomationRefused(
                f"{recent} automatic kills in the last hour (limit {self.max_per_hour}); "
                "escalate to an operator"
            )
        return True


def _recent_automatic(state: KillState, now: datetime) -> int:
    since = now - timedelta(hours=1)
    count = 0
    for k in state.kills:
        if not k.reason.startswith(AUTO_REASON_PREFIX):
            continue
        try:
            engaged = datetime.fromisoformat(k.engaged_at)
        except ValueError:
            count += 1  # unparseable: count it (fail closed)
            continue
        if engaged.tzinfo is None:
            engaged = engaged.replace(tzinfo=UTC)
        if engaged >= since:
            count += 1
    return count
