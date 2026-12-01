"""APIM policy files: well-formed, and consistent with the Python side.

The C# in the fragment cannot run here; these checks catch the mistakes that
would only show on `terraform apply` (malformed XML, wrong variable or named
value names, an encoding the policy cannot decode).
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from stss_kill_switch.controller import KILL_SWITCH_HEADER, NAMED_VALUE
from stss_kill_switch.state import Kill, KillState

INFRA = Path(__file__).resolve().parents[3] / "infra" / "modules" / "kill_switch"
FRAGMENT = INFRA / "policies" / "kill_switch_fragment.xml"
GOVERNANCE = INFRA / "policies" / "governance.xml"


@pytest.mark.parametrize("path", [FRAGMENT, GOVERNANCE])
def test_well_formed(path: Path) -> None:
    ET.parse(path)


def test_fragment_root_and_response() -> None:
    root = ET.parse(FRAGMENT).getroot()
    assert root.tag == "fragment"
    status = root.find(".//return-response/set-status")
    assert status is not None and status.get("code") == "503"
    header = root.find(f".//return-response/set-header[@name='{KILL_SWITCH_HEADER}']/value")
    assert header is not None and header.text == "engaged"


def test_fragment_uses_the_named_values_terraform_creates() -> None:
    text = FRAGMENT.read_text()
    main_tf = (INFRA / "main.tf").read_text()
    used = set(re.findall(r"\{\{([a-z0-9-]+)\}\}", text))
    assert used == {NAMED_VALUE, "kill-switch-agent-ids"}
    for name in used:
        assert f'name                = "{name}"' in main_tf


def test_fragment_reads_documented_variables() -> None:
    text = FRAGMENT.read_text()
    for variable in ("ksAgent", "ksModel", "ksRoute", "jwt"):
        assert f"&quot;{variable}&quot;" in text


def test_fragment_scopes_match_python() -> None:
    text = FRAGMENT.read_text()
    for scope in ("global", "agent", "model", "route"):
        assert f"scope == &quot;{scope}&quot;" in text


def test_named_value_encoding_round_trips() -> None:
    """The fragment decodes base64 -> UTF-8 JSON with a top-level 'kills' array."""
    import base64
    import json

    state = KillState().engage(Kill(scope="route", target="*:web_search", reason="é <&>"))
    decoded = json.loads(base64.b64decode(state.to_base64()).decode("utf-8"))
    assert decoded["kills"][0]["scope"] == "route"
    assert decoded["kills"][0]["target"] == "*:web_search"


def test_governance_policy_never_includes_the_fragment() -> None:
    """The state must stay readable while everything is killed.

    The only fragment it includes is the platform access gate (passed in by
    Terraform as platform_access_fragment), never the kill switch one.
    """
    root = ET.parse(GOVERNANCE).getroot()
    fragments = [f.get("fragment-id") for f in root.iter("include-fragment")]
    assert fragments == ["${platform_access_fragment}"]
    assert "stss-kill-switch" not in GOVERNANCE.read_text()
    assert "kill_switch_fragment" not in GOVERNANCE.read_text()
