"""STSS kill switch: Agent / Route / Model / Global containment for the Mode 1 pilot.

- state       the kill document and its matching rules
- manifest    the inventory of agents, routes, models and tools that can be killed
- enforcer    in-process enforcement (polls the state, fails closed)
- guards      helpers the services call at each choke point
- controller  engage / release / verify (APIM named value or a local file)
- cli         `python -m stss_kill_switch ...`

See README.md in this directory.
"""

from .enforcer import KillSwitch, KillSwitchEngaged, KillSwitchSettings, get_kill_switch
from .guards import enforce, enforce_http, http_error, this_agent
from .state import Kill, KillState, KillStateError

__all__ = [
    "Kill",
    "KillState",
    "KillStateError",
    "KillSwitch",
    "KillSwitchEngaged",
    "KillSwitchSettings",
    "enforce",
    "enforce_http",
    "get_kill_switch",
    "http_error",
    "this_agent",
]
