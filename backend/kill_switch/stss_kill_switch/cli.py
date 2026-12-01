"""Operator CLI: python -m stss_kill_switch <command>.

  status                               show the engaged kills
  engage SCOPE TARGET --reason ... [--incident INC...]
  release SCOPE TARGET
  release-all
  verify [SCOPE TARGET] [--released]   prove enforcement (propagation + APIM probes)
  manifest [--schema]                  print the manifest or its JSON Schema

Automatic containment: when KILL_SWITCH_AUTOMATION_ALLOWED is set (the
kill-switch job, never an operator's session) the CLI only engages the listed
kills, never releases, and rate-limits itself (see automation.py).

Store: the APIM named value (default; `az login` as an operator with API
Management Service Contributor on the instance), or --file PATH for local dev.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

from .automation import AutomationPolicy, AutomationRefused
from .controller import (
    ApimStore,
    Controller,
    FileStore,
    access_token,
    apim_probes,
    arm_token,
    in_app_evidence_kql,
    operator_identity,
    run_probes,
    summarize,
    wait_for_version,
)
from .manifest import load_manifest, manifest_json_schema
from .state import Kill, KillState, KillStateError

DEFAULT_RESOURCE_GROUP = "rg-stss-architecture-design"
DEFAULT_APIM = "apim-stsspilot"
# The Azure CLI is pre-authorized on the agents API (as in scripts/test.sh).
DEFAULT_TOKEN_SCOPE = "api://stss-pilot-agents/.default"


def _subscription_id(arg: str) -> str:
    if arg:
        return arg
    if os.environ.get("AZURE_SUBSCRIPTION_ID"):
        return os.environ["AZURE_SUBSCRIPTION_ID"]
    out = subprocess.run(
        ["az", "account", "show", "--query", "id", "-o", "tsv"],
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0 or not out.stdout.strip():
        sys.exit("Set --subscription-id or AZURE_SUBSCRIPTION_ID (or run `az login`)")
    return out.stdout.strip()


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m stss_kill_switch",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--file", help="Local state file instead of the APIM named value")
    p.add_argument("--subscription-id", default="")
    p.add_argument(
        "--resource-group", default=os.environ.get("RESOURCE_GROUP", DEFAULT_RESOURCE_GROUP)
    )
    p.add_argument("--apim-name", default=os.environ.get("APIM_NAME", DEFAULT_APIM))
    p.add_argument(
        "--gateway-url",
        default=os.environ.get("APIM_BASE_URL", ""),
        help="APIM gateway (default https://<apim-name>.azure-api.net)",
    )
    p.add_argument(
        "--token-scope",
        default=os.environ.get("KILL_SWITCH_TOKEN_SCOPE", DEFAULT_TOKEN_SCOPE),
        help="Token scope for GET /governance/kill-switch (az login token)",
    )
    p.add_argument("--manifest", help="Agent manifest (default: the packaged one)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("status")
    engage = sub.add_parser("engage")
    engage.add_argument("scope", choices=["global", "agent", "route", "model"])
    engage.add_argument(
        "target",
        help="'*' for global; agent_id; '<source>:<target>' (an APIM facade: '*:<facade>'); model",
    )
    engage.add_argument("--reason", required=True)
    engage.add_argument("--incident", default="", help="Incident / ServiceNow ticket number")
    engage.add_argument(
        "--confirm-global",
        action="store_true",
        help="Required for a global kill: every governed call stops",
    )
    engage.add_argument("--verify", action="store_true", help="Run verify afterwards")
    release = sub.add_parser("release")
    release.add_argument("scope", choices=["global", "agent", "route", "model"])
    release.add_argument("target")
    release.add_argument("--verify", action="store_true")
    sub.add_parser("release-all")
    verify = sub.add_parser("verify")
    verify.add_argument("scope", nargs="?")
    verify.add_argument("target", nargs="?")
    verify.add_argument(
        "--released",
        action="store_true",
        help="Expect the scope to be NOT blocked (after a release)",
    )
    verify.add_argument("--timeout", type=float, default=90)
    man = sub.add_parser("manifest")
    man.add_argument("--schema", action="store_true")
    return p


def _gateway(args: argparse.Namespace) -> str:
    return (args.gateway_url or f"https://{args.apim_name}.azure-api.net").rstrip("/")


def _state_url(args: argparse.Namespace) -> str:
    if args.file:
        return f"file://{os.path.abspath(args.file)}"
    return f"{_gateway(args)}/governance/kill-switch"


def _print(obj: object) -> None:
    print(json.dumps(obj, indent=2))


def _verify(
    args: argparse.Namespace,
    controller: Controller,
    state: KillState,
    kill: Kill,
    expect_blocked: bool,
) -> bool:
    token = "" if args.file else access_token(args.token_scope)
    seconds = wait_for_version(
        _state_url(args), state.version, token, timeout=getattr(args, "timeout", 90)
    )
    result = {"state_version": state.version, "propagation_seconds": round(seconds, 1)}
    probes = [] if args.file else apim_probes(kill, _gateway(args), controller.manifest)
    if probes:
        result["apim"] = summarize(run_probes(probes), expect_blocked)
    else:
        result["apim"] = "not enforced at APIM for this scope (or local file store)"
    result["in_app_evidence_kql"] = in_app_evidence_kql(kill)
    _print(result)
    return not probes or result["apim"]["passed"]


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    manifest = load_manifest(args.manifest)
    automation = AutomationPolicy.from_env()
    if automation is not None:
        try:
            automation.check_command(args.command)
        except AutomationRefused as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2

    if args.command == "manifest":
        print(
            manifest_json_schema() if args.schema else manifest.model_dump_json(indent=2),
            end="" if args.schema else "\n",
        )
        return 0

    token = ""
    if args.file:
        store = FileStore(args.file)
    else:
        token = arm_token()
        store = ApimStore(
            _subscription_id(args.subscription_id),
            args.resource_group,
            args.apim_name,
            token=lambda: token,
        )
    controller = Controller(store, manifest)

    try:
        if args.command == "status":
            _print(controller.status().to_dict())
            return 0

        if args.command == "engage":
            if args.scope == "global" and not args.confirm_global:
                print(
                    "A global kill stops every governed call; add --confirm-global", file=sys.stderr
                )
                return 2
            target = "*" if args.scope == "global" else args.target
            identity = operator_identity(token) or os.environ.get("USER", "")
            kill = Kill(
                scope=args.scope,
                target=target,
                reason=args.reason,
                incident_id=args.incident,
                engaged_by=f"automation ({identity})" if automation is not None else identity,
            )
            if automation is not None:
                try:
                    if not automation.check_engage(kill, controller.status()):
                        _print({"already_engaged": kill.label})
                        return 0
                except AutomationRefused as exc:
                    print(f"refused: {exc}", file=sys.stderr)
                    return 2
            state = controller.engage(kill)
            _print({"engaged": kill.label, "state": state.to_dict()})
            if not args.incident:
                print(
                    "warning: no --incident given; record one for the audit trail", file=sys.stderr
                )
            if args.verify:
                return 0 if _verify(args, controller, state, kill, expect_blocked=True) else 1
            return 0

        if args.command == "release":
            target = "*" if args.scope == "global" else args.target
            kill = Kill(scope=args.scope, target=target)
            state = controller.release(args.scope, target)
            _print({"released": kill.label, "state": state.to_dict()})
            if args.verify:
                return 0 if _verify(args, controller, state, kill, expect_blocked=False) else 1
            return 0

        if args.command == "release-all":
            _print({"released": "all", "state": controller.release_all().to_dict()})
            return 0

        if args.command == "verify":
            state = controller.status()
            if args.scope:
                target = "*" if args.scope == "global" else (args.target or "")
                kills = [Kill(scope=args.scope, target=target)]
            else:
                kills = list(state.kills)
            ok = True
            for kill in kills:
                ok = _verify(args, controller, state, kill, expect_blocked=not args.released) and ok
            return 0 if ok else 1
    except (KillStateError, TimeoutError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0
