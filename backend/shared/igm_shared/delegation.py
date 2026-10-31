"""Delegation policy: which callers may have work delegated to which specialist.

The supervisor's LLM only *suggests* specialists; this policy is the control
point where delegation actually happens. It is enforced twice:
  - by the supervisor before publishing a task (WorkflowOrchestrator.fan_out)
  - by the specialist before processing it (AgentWorker), using the groups
    from the verified user token rather than the message body

Configured via DELEGATION_POLICY, a JSON map of specialist -> allowed Entra
group object IDs, e.g. {"hr": ["<hr-users-group-oid>"], "research": []}.
An empty list allows any authenticated caller; unknown specialists are denied.
"""

from __future__ import annotations

import json

from .config import get_settings


class DelegationDenied(Exception):
    """Raised when a caller may not have work delegated to a target."""


def _load_policy() -> dict[str, list[str]]:
    try:
        policy = json.loads(get_settings().delegation_policy)
    except json.JSONDecodeError as exc:
        raise DelegationDenied(f"Invalid DELEGATION_POLICY: {exc}") from exc
    if not isinstance(policy, dict):
        raise DelegationDenied("Invalid DELEGATION_POLICY: expected a JSON object")
    return policy


def authorize_delegation(target: str, caller_groups: list[str]) -> None:
    """Raise DelegationDenied unless a caller in `caller_groups` may use `target`."""
    policy = _load_policy()
    if target not in policy:
        raise DelegationDenied(f"Delegation to '{target}' is not allowed")
    allowed = policy[target] or []
    if allowed and not set(allowed) & set(caller_groups or []):
        raise DelegationDenied(f"Caller is not in a group allowed to use '{target}'")
