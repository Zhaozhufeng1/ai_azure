"""Containment controller, stores, verification and CLI."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest
from stss_kill_switch.cli import main
from stss_kill_switch.controller import (
    ApimStore,
    ConflictError,
    Controller,
    FileStore,
    Probe,
    apim_probes,
    operator_identity,
    run_probes,
    summarize,
    wait_for_version,
)
from stss_kill_switch.manifest import load_manifest
from stss_kill_switch.state import Kill, KillState, KillStateError

GW = "https://apim-stsspilot.azure-api.net"


@pytest.fixture
def manifest():
    return load_manifest()


class TestFileStore:
    def test_engage_and_release(self, tmp_path: Path, manifest) -> None:
        c = Controller(FileStore(tmp_path / "s.json"), manifest)
        c.engage(Kill(scope="agent", target="hr", reason="drill"))
        c.engage(Kill(scope="model", target="gpt-5-mini", reason="eval drift"))
        assert {k.label for k in c.status().kills} == {"agent:hr", "model:gpt-5-mini"}
        state = c.release("agent", "hr")
        assert [k.label for k in state.kills] == ["model:gpt-5-mini"]
        assert c.release_all().kills == ()
        assert c.status().version == 4

    def test_unknown_target_not_written(self, tmp_path: Path, manifest) -> None:
        path = tmp_path / "s.json"
        with pytest.raises(KillStateError):
            Controller(FileStore(path), manifest).engage(Kill(scope="agent", target="payroll"))
        assert not path.exists()

    def test_conflict_detected(self, tmp_path: Path) -> None:
        store = FileStore(tmp_path / "s.json")
        state, etag = store.read()
        store.write(state.engage(Kill(scope="agent", target="hr")), etag)
        with pytest.raises(ConflictError):
            store.write(state.engage(Kill(scope="agent", target="research")), etag)


def named_value(state: KillState) -> dict:
    return {"properties": {"value": state.to_base64()}}


class TestApimStore:
    def make(self, handler) -> ApimStore:
        client = httpx.Client(transport=httpx.MockTransport(handler))
        return ApimStore(
            "sub", "rg", "apim-x", token=lambda: "arm-token", client=client, poll_seconds=0
        )

    def test_read_write_with_etag(self) -> None:
        current = KillState()
        writes: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["Authorization"] == "Bearer arm-token"
            assert "/service/apim-x/namedValues/kill-switch-state" in request.url.path
            if request.method == "GET":
                return httpx.Response(200, json=named_value(current), headers={"ETag": '"e1"'})
            writes.append(request)
            return httpx.Response(200, json={})

        store = self.make(handler)
        state = Controller(store, load_manifest()).engage(Kill(scope="agent", target="hr"))
        [write] = writes
        assert write.method == "PATCH"
        assert write.headers["If-Match"] == '"e1"'
        sent = json.loads(write.content)["properties"]["value"]
        assert KillState.from_base64(sent) == state

    def test_conflict_retried(self) -> None:
        stored = [KillState()]
        patches = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal patches
            if request.method == "GET":
                return httpx.Response(200, json=named_value(stored[0]), headers={"ETag": "e"})
            patches += 1
            if patches == 1:
                # Another operator wrote in between.
                stored[0] = stored[0].engage(Kill(scope="agent", target="research"))
                return httpx.Response(412)
            stored[0] = KillState.from_base64(json.loads(request.content)["properties"]["value"])
            return httpx.Response(200, json={})

        state = Controller(self.make(handler), load_manifest()).engage(
            Kill(scope="agent", target="hr")
        )
        assert {k.label for k in state.kills} == {"agent:research", "agent:hr"}
        assert patches == 2

    def test_long_running_update_followed(self) -> None:
        polls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal polls
            if request.url.path.endswith("/operations/op1"):
                polls += 1
                status = "InProgress" if polls == 1 else "Succeeded"
                return httpx.Response(200, json={"status": status})
            if request.method == "GET":
                return httpx.Response(200, json=named_value(KillState()), headers={"ETag": "e"})
            return httpx.Response(
                202, headers={"Azure-AsyncOperation": "https://management.azure.com/operations/op1"}
            )

        store = self.make(handler)
        store.write(KillState(version=1), "e")
        assert polls == 2

    def test_failed_long_running_update(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/operations/op1"):
                return httpx.Response(200, json={"status": "Failed"})
            return httpx.Response(
                202, headers={"Azure-AsyncOperation": "https://management.azure.com/operations/op1"}
            )

        with pytest.raises(RuntimeError, match="Failed"):
            self.make(handler).write(KillState(version=1), "e")


def test_operator_identity() -> None:
    claims = base64.urlsafe_b64encode(json.dumps({"upn": "ops@contoso.com"}).encode()).decode()
    assert operator_identity(f"h.{claims.rstrip('=')}.s") == "ops@contoso.com"
    assert operator_identity("not-a-jwt") == ""


class TestVerification:
    def test_probes_per_scope(self, manifest) -> None:
        def names(scope: str, target: str) -> list[str]:
            return [p.name for p in apim_probes(Kill(scope=scope, target=target), GW, manifest)]

        assert names("global", "*") == ["supervisor facade", "model gpt-5-mini via /openai"]
        assert names("agent", "supervisor") == ["supervisor facade"]
        assert names("model", "gpt-5-mini") == ["model gpt-5-mini via /openai"]
        # Enforced in the services only: verified from their events.
        assert names("agent", "hr") == []
        assert names("route", "*:web_search") == []
        assert names("model", "gpt-4.1-mini") == []
        # Outbound facades: checked in APIM before the token, so probed anonymously.
        assert names("route", "*:keyvault") == ["facade /keyvault"]
        assert names("route", "*:mcp") == ["facade /mcp"]
        probe = apim_probes(Kill(scope="route", target="*:search"), GW, manifest)[0]
        assert (probe.method, probe.url) == ("GET", f"{GW}/search/")

    def test_run_probes_detects_kill_switch_503(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert "Authorization" not in request.headers
            if "/openai/" in request.url.path:
                return httpx.Response(503, headers={"X-STSS-Kill-Switch": "engaged"})
            if "/backend-down/" in request.url.path:
                return httpx.Response(503)  # a 503 from elsewhere is not the kill switch
            return httpx.Response(401)

        probes = [
            Probe("model", "POST", f"{GW}/openai/deployments/m/chat/completions"),
            Probe("other 503", "GET", f"{GW}/backend-down/x"),
            Probe("open", "GET", f"{GW}/supervisor/healthz"),
        ]
        run_probes(probes, client=httpx.Client(transport=httpx.MockTransport(handler)))
        assert [p.blocked for p in probes] == [True, False, False]
        assert summarize(probes[:1], expect_blocked=True)["passed"]
        assert not summarize(probes, expect_blocked=True)["passed"]
        assert summarize(probes[1:], expect_blocked=False)["passed"]

    def test_wait_for_version_over_http(self) -> None:
        versions = iter([1, 1, 2])

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["Authorization"] == "Bearer t"
            return httpx.Response(200, json={"version": next(versions), "kills": []})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        seconds = wait_for_version(
            f"{GW}/governance/kill-switch", 2, "t", client=client, poll_seconds=0
        )
        assert seconds >= 0

    def test_wait_for_version_times_out(self, tmp_path: Path) -> None:
        with pytest.raises(TimeoutError):
            wait_for_version(f"file://{tmp_path}/none.json", 1, timeout=0, poll_seconds=0)


class TestCli:
    def run(self, path: Path, *args: str) -> int:
        return main(["--file", str(path), *args])

    def test_engage_status_release(self, tmp_path: Path, capsys) -> None:
        path = tmp_path / "s.json"
        assert (
            self.run(
                path, "engage", "route", "*:web_search", "--reason", "drill", "--incident", "INC9"
            )
            == 0
        )
        assert self.run(path, "status") == 0
        out = capsys.readouterr().out
        assert '"target": "*:web_search"' in out and '"incident_id": "INC9"' in out
        assert self.run(path, "release", "route", "*:web_search", "--verify") == 0
        assert KillState.from_json(path.read_text()).kills == ()

    def test_global_needs_confirmation(self, tmp_path: Path) -> None:
        path = tmp_path / "s.json"
        assert self.run(path, "engage", "global", "*", "--reason", "r") == 2
        assert not path.exists()
        assert self.run(path, "engage", "global", "*", "--reason", "r", "--confirm-global") == 0

    def test_unknown_target_fails(self, tmp_path: Path, capsys) -> None:
        assert self.run(tmp_path / "s.json", "engage", "agent", "payroll", "--reason", "r") == 1
        assert "Unknown agent" in capsys.readouterr().err

    def test_release_not_engaged_fails(self, tmp_path: Path) -> None:
        assert self.run(tmp_path / "s.json", "release", "agent", "hr") == 1

    def test_verify_engaged_file_store(self, tmp_path: Path) -> None:
        path = tmp_path / "s.json"
        self.run(path, "engage", "agent", "hr", "--reason", "r")
        assert self.run(path, "verify") == 0
