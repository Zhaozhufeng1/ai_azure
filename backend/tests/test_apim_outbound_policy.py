"""The APIM outbound facade policy (infra/modules/apim/policies/passthrough.xml).

Rendered here the way Terraform's templatefile() renders it in
infra/apim_outbound.tf, then checked: well-formed XML, the caller's own token
is validated and forwarded (APIM never substitutes its own identity), only the
listed callers pass, and the kill switch runs before and after authentication.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
POLICY = REPO / "infra/modules/apim/policies/passthrough.xml"
OUTBOUND_TF = REPO / "infra/apim_outbound.tf"


def render(route: str, audiences: list[str], callers: list[str], fragment: str) -> str:
    """Minimal templatefile(): the for-loop, the join() and the plain variables."""
    text = POLICY.read_text()
    loop = re.compile(r"%\{ for audience in audiences ~\}\n(.*?)%\{ endfor ~\}\n", re.S)
    text = loop.sub(
        lambda m: "".join(m.group(1).replace("${audience}", a) for a in audiences), text
    )
    joined = ", ".join(f"&quot;{c}&quot;" for c in callers)
    text = re.sub(r"\$\{join\(.*?\)\}", joined, text)
    text = text.replace("${route}", route).replace("${kill_switch_fragment}", fragment)
    assert "${" not in text.replace("$${", ""), "unrendered template variable"
    return text.replace("$${", "${")


def _keyvault_policy() -> ET.Element:
    xml = render(
        "keyvault",
        ["https://vault.azure.net", "https://vault.azure.net/"],
        ["client-hr", "client-mcp"],
        "stss-kill-switch",
    )
    return ET.fromstring(xml)


def test_renders_to_well_formed_xml() -> None:
    assert _keyvault_policy().tag == "policies"


def test_validates_the_callers_token_for_the_backend_audience() -> None:
    jwt = _keyvault_policy().find(".//validate-jwt")
    assert jwt is not None
    assert jwt.get("header-name") == "Authorization"
    assert [a.text for a in jwt.findall("./audiences/audience")] == [
        "https://vault.azure.net",
        "https://vault.azure.net/",
    ]
    issuers = [i.text for i in jwt.findall("./issuers/issuer")]
    # Managed identity tokens for Azure services are v1 (sts.windows.net).
    assert any(i.startswith("https://sts.windows.net/") for i in issuers)
    assert any(i.endswith("/v2.0") for i in issuers)


def test_only_listed_callers_pass() -> None:
    root = _keyvault_policy()
    condition = root.find(".//choose/when").get("condition")
    assert '"client-hr", "client-mcp"' in condition
    assert root.find(".//choose/when/return-response/set-status").get("code") == "403"


def test_forwards_the_callers_token_unchanged() -> None:
    """No managed-identity substitution: backends keep authorizing each caller."""
    root = _keyvault_policy()
    assert root.find(".//authentication-managed-identity") is None
    assert root.find(".//set-header[@name='Authorization']") is None


def test_kill_switch_before_and_after_authentication() -> None:
    inbound = list(_keyvault_policy().find("inbound"))
    tags = [el.tag for el in inbound]
    jwt_at = tags.index("validate-jwt")
    fragments = [i for i, t in enumerate(tags) if t == "include-fragment"]
    assert len(fragments) == 2
    assert fragments[0] < jwt_at < fragments[1]
    route = inbound[tags.index("set-variable")]
    assert route.get("name") == "ksRoute" and route.get("value") == "*:keyvault"


def test_terraform_passes_every_template_variable() -> None:
    tf = OUTBOUND_TF.read_text()
    for variable in ("route", "audiences", "allowed_client_ids", "kill_switch_fragment"):
        assert re.search(rf"\b{variable}\s*=", tf), variable
