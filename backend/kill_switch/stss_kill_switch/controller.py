"""Containment controller: change the kill switch state and verify enforcement.

Stores:
  ApimStore  the APIM named value `kill-switch-state` (base64 JSON), written
             through Azure Resource Manager as the signed-in operator
             (`az login`; needs API Management Service Contributor). ARM's
             Activity Log records who wrote it. Writes use the named value's
             ETag, so two operators cannot overwrite each other's change.
  FileStore  a JSON file, for local dev (KILL_SWITCH_STATE_URL=file://...).

Verification (facet 9, "prove enforcement"):
  1. wait until the state URL the services poll serves the new version
     (measures propagation through APIM);
  2. probe APIM: a killed scope answers 503 with X-STSS-Kill-Switch: engaged
     before any authentication, so the probes need no token (an open scope
     answers 401). Scopes only enforced inside the services (specialists,
     tools, specific routes) are verified from their kill_switch_blocked /
     kill_switch_state_changed events.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx

from .enforcer import read_state_file
from .manifest import Manifest
from .state import WILDCARD, Kill, KillState, KillStateError, split_route

ARM = "https://management.azure.com"
ARM_API_VERSION = "2022-08-01"
NAMED_VALUE = "kill-switch-state"
KILL_SWITCH_HEADER = "X-STSS-Kill-Switch"


class ConflictError(RuntimeError):
    """The state changed between read and write."""


class Store(Protocol):
    def read(self) -> tuple[KillState, str]: ...  # (state, etag)

    def write(self, state: KillState, etag: str) -> None: ...


# ---------------------------------------------------------------------------
# Stores
# ---------------------------------------------------------------------------


class FileStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def read(self) -> tuple[KillState, str]:
        state = read_state_file(self.path)
        return state, str(state.version)

    def write(self, state: KillState, etag: str) -> None:
        current, current_etag = self.read()
        if current_etag != etag:
            raise ConflictError(f"State changed (now version {current.version})")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state.to_dict(), indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)


def arm_token() -> str:
    return access_token(f"{ARM}/.default")


def access_token(scope: str) -> str:
    """Token for the signed-in operator (az login) or a managed identity."""
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential().get_token(scope).token


class ApimStore:
    def __init__(
        self,
        subscription_id: str,
        resource_group: str,
        apim_name: str,
        token: Callable[[], str] = arm_token,
        client: httpx.Client | None = None,
        poll_seconds: float = 2.0,
    ) -> None:
        self.url = (
            f"{ARM}/subscriptions/{subscription_id}/resourceGroups/{resource_group}"
            f"/providers/Microsoft.ApiManagement/service/{apim_name}/namedValues/{NAMED_VALUE}"
        )
        self._token = token
        self._client = client or httpx.Client(timeout=30)
        self._poll_seconds = poll_seconds

    def _headers(self, **extra: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token()}", **extra}

    def read(self) -> tuple[KillState, str]:
        resp = self._client.get(
            self.url, params={"api-version": ARM_API_VERSION}, headers=self._headers()
        )
        resp.raise_for_status()
        value = resp.json()["properties"].get("value", "")
        return KillState.from_base64(value), resp.headers.get("ETag", "*")

    def write(self, state: KillState, etag: str) -> None:
        resp = self._client.patch(
            self.url,
            params={"api-version": ARM_API_VERSION},
            headers=self._headers(**{"If-Match": etag}),
            json={"properties": {"value": state.to_base64()}},
        )
        if resp.status_code == 412:
            raise ConflictError("State changed since it was read")
        resp.raise_for_status()
        if resp.status_code == 202:
            self._wait(resp)

    def _wait(self, resp: httpx.Response, timeout: float = 120) -> None:
        """Follow ARM's long-running operation until it finishes."""
        url = resp.headers.get("Azure-AsyncOperation") or resp.headers.get("Location")
        deadline = time.monotonic() + timeout
        while url and time.monotonic() < deadline:
            time.sleep(self._poll_seconds)
            poll = self._client.get(url, headers=self._headers())
            poll.raise_for_status()
            if poll.status_code == 202:
                continue
            status = (poll.json() or {}).get("status", "Succeeded") if poll.content else "Succeeded"
            if status in ("Succeeded", "succeeded"):
                return
            if status in ("Failed", "Canceled", "failed", "canceled"):
                raise RuntimeError(f"Named value update {status}: {poll.text[:300]}")
        if url:
            raise TimeoutError("Named value update did not finish in time")


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------


def operator_identity(token: str) -> str:
    """UPN (or object ID) of the signed-in operator, from an access token's claims."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return ""
    return str(claims.get("upn") or claims.get("unique_name") or claims.get("oid") or "")


class Controller:
    def __init__(self, store: Store, manifest: Manifest, retries: int = 3) -> None:
        self.store = store
        self.manifest = manifest
        self.retries = retries

    def status(self) -> KillState:
        return self.store.read()[0]

    def _update(self, change: Callable[[KillState], KillState]) -> KillState:
        for _ in range(self.retries):
            state, etag = self.store.read()
            new = change(state)
            try:
                self.store.write(new, etag)
                return new
            except ConflictError:
                continue
        raise ConflictError("State kept changing; try again")

    def engage(self, kill: Kill) -> KillState:
        self.manifest.validate_kill(kill)
        return self._update(lambda s: s.engage(kill))

    def release(self, scope: str, target: str) -> KillState:
        return self._update(lambda s: s.release(scope, target))

    def release_all(self) -> KillState:
        return self._update(lambda s: s.release_all())


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


@dataclass
class Probe:
    name: str
    method: str
    url: str
    status: int = 0
    blocked: bool = False
    error: str = ""

    def ok(self, expect_blocked: bool) -> bool:
        return not self.error and self.blocked == expect_blocked


def wait_for_version(
    state_url: str,
    version: int,
    token: str = "",
    timeout: float = 90,
    client: httpx.Client | None = None,
    poll_seconds: float = 2.0,
) -> float:
    """Seconds until the state URL serves `version` or newer; raises TimeoutError."""
    client = client or httpx.Client(timeout=10)
    headers = {"Cache-Control": "no-cache"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    started = time.monotonic()
    while True:
        try:
            if state_url.startswith("file://"):
                served = read_state_file(state_url[len("file://") :]).version
            else:
                resp = client.get(state_url, headers=headers)
                resp.raise_for_status()
                served = KillState.from_dict(resp.json()).version
            if served >= version:
                return time.monotonic() - started
        except (httpx.HTTPError, KillStateError, ValueError):
            pass
        if time.monotonic() - started > timeout:
            raise TimeoutError(f"{state_url} did not serve version {version} in {timeout:.0f}s")
        time.sleep(poll_seconds)


def apim_probes(kill: Kill, gateway_url: str, manifest: Manifest) -> list[Probe]:
    """APIM requests that must be refused when `kill` is engaged (empty: in-app only)."""
    gw = gateway_url.rstrip("/")
    supervisor = Probe("supervisor facade", "GET", f"{gw}/supervisor/healthz")

    def model(model_id: str) -> Probe:
        return Probe(
            f"model {model_id} via /openai",
            "POST",
            f"{gw}/openai/deployments/{model_id}/chat/completions?api-version=2024-06-01",
        )

    if kill.scope == "global":
        gated = sorted(m.model_id for m in manifest.models if "apim.aoai" in m.enforced_at)
        return [supervisor, model(gated[0])]
    if kill.scope == "agent" and kill.target == "supervisor":
        return [supervisor]
    if kill.scope == "model":
        entry = next(m for m in manifest.models if m.model_id == kill.target)
        return [model(kill.target)] if "apim.aoai" in entry.enforced_at else []
    if kill.scope == "route":
        # '*:<facade>' (and '*:mcp', the MCP facade): the facade policy checks
        # the route before the token, so an anonymous request gets the 503.
        source, target = split_route(kill.target)
        if source == WILDCARD and (target in manifest.facade_ids or target == "mcp"):
            return [Probe(f"facade /{target}", "GET", f"{gw}/{target}/")]
    return []


def run_probes(probes: list[Probe], client: httpx.Client | None = None) -> list[Probe]:
    """Send each probe without a token; `blocked` = 503 from the kill switch policy."""
    client = client or httpx.Client(timeout=15)
    headers = {"Content-Type": "application/json"}
    for probe in probes:
        try:
            resp = client.request(probe.method, probe.url, headers=headers, content=b"{}")
            probe.status = resp.status_code
            probe.blocked = (
                resp.status_code == 503 and resp.headers.get(KILL_SWITCH_HEADER) == "engaged"
            )
        except httpx.HTTPError as exc:
            probe.error = str(exc)
    return probes


def in_app_evidence_kql(kill: Kill, minutes: int = 30) -> str:
    """Log Analytics query showing which replicas enforce the state and what they blocked."""
    return (
        "AppTraces\n"
        f"| where TimeGenerated > ago({minutes}m)\n"
        '| where tostring(Properties.event_type) in ("kill_switch_state_changed", '
        '"kill_switch_blocked")\n'
        "| project TimeGenerated, AppRoleName, Event = tostring(Properties.event_type),\n"
        "          Version = tostring(Properties.version), Kills = tostring(Properties.kills),\n"
        "          Point = tostring(Properties.enforcement_point),\n"
        "          Reason = tostring(Properties.reason)\n"
        "| order by TimeGenerated desc"
        f"  // expect {kill.label} in Kills / blocked events"
    )


def summarize(probes: list[Probe], expect_blocked: bool) -> dict[str, Any]:
    return {
        "expect": "blocked" if expect_blocked else "not blocked",
        "passed": all(p.ok(expect_blocked) for p in probes),
        "probes": [
            {
                "name": p.name,
                "url": p.url,
                "status": p.status,
                "blocked": p.blocked,
                "error": p.error,
            }
            for p in probes
        ],
    }
