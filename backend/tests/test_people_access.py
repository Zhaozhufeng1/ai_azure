"""Tests for who may do what: the people files, the APIM gate, the access review.

infra/env/<stage>/people/ lists, one YAML file per group, who may use the
platform (infra/access reads it). These tests run on every pull request, so a
bad change is caught before the operator plans it; Terraform checks the same
rules again at plan time (infra/access/people.tf, terraform_data.people_rules).

The agents app does not require assignment (Entra ID Free cannot assign an app
to a group), so APIM admits users by their groups: the fragment
stss-platform-access, included after validate-jwt by every API that accepts a
token for the agents app. These tests check the fragment and where it is
included. The C# cannot run here.

scripts/access_review.py: the review logic (pure), without Azure.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
ENV = REPO / "infra" / "env"
PEOPLE_DIRS = sorted(p for p in ENV.glob("*/people") if p.is_dir()) + [ENV / "people.example"]
ACCESS = REPO / "infra" / "access"
APIM_POLICIES = REPO / "infra" / "modules" / "apim" / "policies"
KILL_SWITCH_POLICIES = REPO / "infra" / "modules" / "kill_switch" / "policies"
FRAGMENT = APIM_POLICIES / "platform_access_fragment.xml"

GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
KEY = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
GROUP_FOLDERS = ("agent-users", "documents", "env")
REQUIRED_FILES = ("operators.yaml", "app-roles.yaml", "teams.yaml", "directory-roles.yaml")
PHOENIX_ROLES = {"admin", "member", "viewer"}


def _yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text())


def _allowed_directory_roles() -> set[str]:
    """The allow list in infra/access/directory_roles.tf."""
    text = (ACCESS / "directory_roles.tf").read_text()
    block = re.search(r"allowed_directory_roles = \[(.*?)\]", text, re.S)
    assert block, "allowed_directory_roles not found"
    return set(re.findall(r'"([^"]+)"', block.group(1)))


def _specialists() -> set[str]:
    registry = _yaml(REPO / "infra" / "agents.yaml")
    return {name for name, a in registry.items() if a["kind"] == "specialist"}


def _entries(people_dir: Path) -> list[tuple[str, dict[str, Any], bool]]:
    """(where, entry, users_only) for every entry of every list."""
    out: list[tuple[str, dict[str, Any], bool]] = []
    out += [("operators.yaml", e, True) for e in _yaml(people_dir / "operators.yaml")["operators"]]
    for folder in GROUP_FOLDERS:
        for f in sorted((people_dir / folder).glob("*.yaml")):
            out += [(f"{folder}/{f.name}", e, False) for e in _yaml(f)["members"]]
    roles = _yaml(people_dir / "app-roles.yaml")
    out += [("app-roles.yaml ingestion", e, True) for e in roles.get("ingestion", [])]
    for role, people in roles.get("phoenix", {}).items():
        out += [(f"app-roles.yaml phoenix.{role}", e, True) for e in people]
    for key, team in _yaml(people_dir / "teams.yaml").items():
        out += [(f"teams.yaml {key} owners", e, True) for e in team.get("owners", [])]
    for role, people in _yaml(people_dir / "directory-roles.yaml").items():
        out += [(f"directory-roles.yaml {role}", e, True) for e in people]
    return out


@pytest.fixture(params=PEOPLE_DIRS, ids=lambda p: str(p.relative_to(ENV)))
def people_dir(request: pytest.FixtureRequest) -> Path:
    return request.param


class TestPeopleFiles:
    """The same rules as terraform_data.people_rules (infra/access/people.tf)."""

    def test_dev_has_people(self) -> None:
        assert (ENV / "dev" / "people") in PEOPLE_DIRS

    def test_required_files_are_yaml_documents(self, people_dir: Path) -> None:
        # An empty file decodes to null, which Terraform cannot iterate: use {}.
        for name in REQUIRED_FILES:
            assert isinstance(_yaml(people_dir / name), dict), (
                f"{name} must be a map ({{}} if empty)"
            )
        for folder in GROUP_FOLDERS:
            for f in (people_dir / folder).glob("*.yaml"):
                doc = _yaml(f)
                assert isinstance(doc, dict) and isinstance(doc.get("members"), list), (
                    f"{folder}/{f.name} must have members: [...] ([] if empty)"
                )

    def test_only_known_files(self, people_dir: Path) -> None:
        """A file Terraform does not read would look like access but grant none."""
        allowed = set(REQUIRED_FILES) | {"README.md"}
        for path in people_dir.rglob("*"):
            if path.is_dir():
                assert path.name in GROUP_FOLDERS, f"unexpected folder {path}"
                continue
            rel = path.relative_to(people_dir)
            if len(rel.parts) == 1:
                assert rel.name in allowed, f"unexpected file {rel}"
            else:
                assert rel.parts[0] in GROUP_FOLDERS and rel.suffix == ".yaml", f"unexpected {rel}"

    def test_at_least_one_operator(self, people_dir: Path) -> None:
        assert _yaml(people_dir / "operators.yaml")["operators"]

    def test_every_entry_is_a_named_user_or_a_known_team(self, people_dir: Path) -> None:
        teams = set(_yaml(people_dir / "teams.yaml"))
        problems = []
        for where, e, users_only in _entries(people_dir):
            if not isinstance(e, dict):
                problems.append(f"{where}: {e!r} is not {{id, name}} or {{team}}")
            elif "team" in e:
                if users_only:
                    problems.append(f"{where}: teams cannot be listed here (users only)")
                if "id" in e:
                    problems.append(f"{where}: both id and team")
                if e["team"] not in teams:
                    problems.append(f"{where}: team {e['team']} is not in teams.yaml")
            else:
                if not GUID.match(str(e.get("id", ""))):
                    problems.append(f"{where}: {e.get('id')!r} is not an object ID")
                if not str(e.get("name", "")).strip():
                    problems.append(f"{where}: {e.get('id')} has no name")
        assert not problems, "\n".join(problems)

    def test_no_one_listed_twice(self, people_dir: Path) -> None:
        lists: dict[str, list[str]] = {}
        for where, e, _ in _entries(people_dir):
            key = f"team:{e['team']}" if "team" in e else str(e.get("id"))
            lists.setdefault(where, []).append(key)
        twice = [w for w, keys in lists.items() if len(keys) != len(set(keys))]
        assert not twice, f"listed twice in {twice}"

    def test_no_email_addresses(self, people_dir: Path) -> None:
        """Object IDs and display names only (personal data kept to the minimum)."""
        for path in people_dir.rglob("*.yaml"):
            assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", path.read_text()), path

    def test_agent_user_files_are_specialists(self, people_dir: Path) -> None:
        files = {f.stem for f in (people_dir / "agent-users").glob("*.yaml")}
        assert files <= _specialists(), (
            "agent-users/<name>.yaml must name a specialist of agents.yaml"
        )

    def test_teams(self, people_dir: Path) -> None:
        for key, team in _yaml(people_dir / "teams.yaml").items():
            assert KEY.match(key), key
            assert str(team.get("description", "")).strip(), f"team {key} has no description"
            assert team.get("owners"), f"team {key} has no owner"

    def test_app_roles(self, people_dir: Path) -> None:
        roles = _yaml(people_dir / "app-roles.yaml")
        assert set(roles) <= {"ingestion", "phoenix"}
        assert set(roles.get("phoenix", {})) <= PHOENIX_ROLES

    def test_directory_roles_are_least_privilege(self, people_dir: Path) -> None:
        roles = set(_yaml(people_dir / "directory-roles.yaml"))
        assert roles <= _allowed_directory_roles()

    def test_privileged_roles_are_not_allowed(self) -> None:
        allowed = _allowed_directory_roles()
        for role in ("Global Administrator", "Privileged Role Administrator"):
            assert role not in allowed


class TestReviewedChanges:
    def test_codeowners_cover_every_people_directory(self) -> None:
        lines = [
            line.split()[0]
            for line in (REPO / ".github" / "CODEOWNERS").read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
        assert "/infra/env/*/people/" in lines
        assert "/.github/CODEOWNERS" in lines

    def test_members_tfvars_is_retired(self) -> None:
        assert not (ENV / "members.tfvars.example").exists()
        assert "members.tfvars" not in (REPO / "Makefile").read_text()
        assert "members.tfvars" not in (ACCESS / "variables.tf").read_text()

    def test_access_plan_applies_only_merged_people(self) -> None:
        makefile = (REPO / "Makefile").read_text()
        plan = makefile[makefile.index("access-plan:") : makefile.index("access-apply:")]
        assert "git diff --quiet origin/main -- $(PEOPLE_DIR)" in plan
        assert "ALLOW_UNMERGED_PEOPLE" in plan


def _render(path: Path) -> str:
    """templatefile() with the fragment names Terraform passes."""
    text = path.read_text()
    text = text.replace("${platform_access_fragment}", "stss-platform-access")
    text = text.replace("${kill_switch_fragment}", "stss-kill-switch")
    text = text.replace("${registry_b64}", "e30=")
    return text.replace("$${", "${")


class TestPlatformAccessGate:
    def test_fragment_is_well_formed(self) -> None:
        assert ET.parse(FRAGMENT).getroot().tag == "fragment"

    def test_fragment_uses_only_its_named_value(self) -> None:
        assert set(re.findall(r"\{\{([a-z0-9-]+)\}\}", FRAGMENT.read_text())) == {
            "platform-user-groups"
        }

    def test_fragment_refuses_with_403_and_a_detail(self) -> None:
        root = ET.parse(FRAGMENT).getroot()
        status = root.find(".//return-response/set-status")
        body = root.find(".//return-response/set-body")
        assert status is not None and status.get("code") == "403"
        assert body is not None and json.loads(body.text or "")["detail"]

    def test_fragment_ignores_the_user_role(self) -> None:
        condition = ET.parse(FRAGMENT).getroot().find(".//when").get("condition")  # type: ignore[union-attr]
        assert 'role != "User"' in condition
        assert 'claims.ContainsKey("groups")' in condition

    @pytest.mark.parametrize(
        "policy",
        [
            APIM_POLICIES / "agent.xml",
            KILL_SWITCH_POLICIES / "governance.xml",
            KILL_SWITCH_POLICIES / "governance_agents.xml",
        ],
        ids=lambda p: p.name,
    )
    def test_gate_follows_token_validation(self, policy: Path) -> None:
        inbound = ET.fromstring(_render(policy)).find("inbound")
        assert inbound is not None
        children = list(inbound)
        tags = [c.tag for c in children]
        jwt = tags.index("validate-jwt")
        assert children[jwt].get("output-token-variable-name") == "jwt"
        gate = children[jwt + 1]
        assert gate.tag == "include-fragment" and gate.get("fragment-id") == "stss-platform-access"

    def test_agents_app_does_not_require_assignment(self) -> None:
        identity = (REPO / "infra" / "modules" / "identity" / "main.tf").read_text()
        block = identity[identity.index('resource "azuread_service_principal" "agents"') :]
        block = block[: block.index("\n}\n")]
        assert "app_role_assignment_required = false" in block

    def test_no_user_role_assignments(self) -> None:
        assert "chatbot_user" not in (ACCESS / "people.tf").read_text()


def _load_review_module() -> Any:
    path = REPO / "scripts" / "access_review.py"
    spec = importlib.util.spec_from_file_location("access_review", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["access_review"] = module
    spec.loader.exec_module(module)
    return module


ar = _load_review_module()
NOW = datetime(2026, 11, 23, 6, 0, tzinfo=UTC)
ALICE = {
    "id": "a" * 8 + "-0000-0000-0000-" + "0" * 12,
    "name": "Alice",
    "userType": "Member",
    "accountEnabled": True,
}
BOB = {
    "id": "b" * 8 + "-0000-0000-0000-" + "0" * 12,
    "name": "Bob",
    "userType": "Guest",
    "accountEnabled": True,
}
CAROL = {
    "id": "c" * 8 + "-0000-0000-0000-" + "0" * 12,
    "name": "Carol",
    "userType": "Member",
    "accountEnabled": False,
}


def _groups() -> list[Any]:
    team = {"id": "t" * 8, "name": "stss-pilot-team-hr-london", "type": "group"}
    return [
        ar.Group(
            id="g1",
            name="stss-pilot-hr-agent-users",
            owners=[{"id": "o1", "name": "Owner"}],
            members=[{"id": ALICE["id"], "name": "Alice", "type": "user"}, team],
            users=[ALICE, BOB],
        ),
        ar.Group(
            id="g2", name="stss-pilot-team-hr-london", owners=[], members=[], users=[BOB, CAROL]
        ),
    ]


class TestAccessReview:
    def test_users_are_indexed_across_groups(self) -> None:
        review = ar.build_review(_groups(), {}, prefix="stss-pilot-", days=30, now=NOW)
        assert set(review.users) == {ALICE["id"], BOB["id"], CAROL["id"]}
        assert review.users[BOB["id"]].groups == [
            "stss-pilot-hr-agent-users",
            "stss-pilot-team-hr-london",
        ]

    def test_findings(self) -> None:
        seen = {ALICE["id"]: "2026-11-20 09:00"}
        review = ar.build_review(_groups(), seen, prefix="stss-pilot-", days=30, now=NOW)
        assert [u.name for u in review.disabled] == ["Carol"]
        assert [u.name for u in review.inactive] == ["Bob"]  # disabled Carol is reported once
        assert [u.name for u in review.guests] == ["Bob"]
        assert [g.name for g in review.ownerless] == ["stss-pilot-team-hr-london"]

    def test_unknown_activity_reports_nobody_inactive(self) -> None:
        review = ar.build_review(_groups(), None, prefix="stss-pilot-", days=30, now=NOW)
        assert review.inactive == []
        assert "Activity unknown" in ar.render_markdown(review)

    def test_report_and_snapshot(self) -> None:
        review = ar.build_review(_groups(), {}, prefix="stss-pilot-", days=30, now=NOW)
        report = ar.render_markdown(review)
        assert "stss-pilot-team-hr-london" in report  # the nested team is shown
        assert "Generated 2026-11-23 06:00 UTC" in report
        snap = ar.snapshot(review)
        assert json.loads(json.dumps(snap))["groups"][0]["users"] == [ALICE["id"], BOB["id"]]

    def test_markdown_cells_are_escaped(self) -> None:
        odd = dict(ALICE, name="A | B")
        group = ar.Group(id="g", name="stss-pilot-x", owners=[{"id": "o", "name": "O"}], users=[odd])
        review = ar.build_review([group], {}, prefix="stss-pilot-", days=30, now=NOW)
        assert "A \\| B" in ar.render_markdown(review)


class FakeGraph:
    """Answers az rest calls: POST /$batch and GET next pages, recording each call."""

    def __init__(self, throttle_once: set[str] | None = None, pages: int = 1) -> None:
        self.calls: list[tuple[str, int]] = []
        self.throttle_once = set(throttle_once or ())
        self.pages = pages

    def __call__(self, *args: str) -> Any:
        opts = dict(zip(args[::2], args[1::2], strict=False))
        if opts["--method"] == "get":
            self.calls.append(("get", 1))
            return {"value": [{"id": "next-page-item"}]}
        requests = json.loads(opts["--body"])["requests"]
        self.calls.append(("batch", len(requests)))
        responses = []
        for r in requests:
            if r["url"] in self.throttle_once:
                self.throttle_once.discard(r["url"])
                responses.append({"id": r["id"], "status": 429, "headers": {"Retry-After": "3"}})
                continue
            body: dict[str, Any] = {"value": [{"id": r["url"]}]}
            if self.pages > 1:
                body["@odata.nextLink"] = "https://graph.microsoft.com/v1.0/next"
            responses.append({"id": r["id"], "status": 200, "body": body})
        return {"responses": responses}


class TestGraphBatching:
    """Deploy-time Graph calls: 20 requests per $batch, throttled ones retried."""

    def test_requests_go_twenty_per_batch(self) -> None:
        graph = FakeGraph()
        urls = {f"k{i}": f"/groups/{i}/owners" for i in range(45)}
        found = ar.graph_batch(urls, rest=graph, sleep=lambda _: None)
        assert graph.calls == [("batch", 20), ("batch", 20), ("batch", 5)]
        assert found["k7"] == [{"id": "/groups/7/owners"}]

    def test_throttled_requests_are_retried_after_retry_after(self) -> None:
        graph = FakeGraph(throttle_once={"/groups/2/owners"})
        waits: list[float] = []
        found = ar.graph_batch(
            {f"k{i}": f"/groups/{i}/owners" for i in range(3)}, rest=graph, sleep=waits.append
        )
        assert graph.calls == [("batch", 3), ("batch", 1)]
        assert waits == [3.0]
        assert set(found) == {"k0", "k1", "k2"}

    def test_next_pages_are_followed(self) -> None:
        graph = FakeGraph(pages=2)
        found = ar.graph_batch({"k": "/groups/1/members"}, rest=graph, sleep=lambda _: None)
        assert found["k"] == [{"id": "/groups/1/members"}, {"id": "next-page-item"}]

    def test_a_failed_request_raises(self) -> None:
        def rest(*_: str) -> Any:
            return {
                "responses": [
                    {"id": "0", "status": 403, "body": {"error": {"message": "Forbidden"}}}
                ]
            }

        with pytest.raises(RuntimeError, match="Forbidden"):
            ar.graph_batch({"k": "/groups/1/owners"}, rest=rest, sleep=lambda _: None)

    def test_fetch_groups_batches_three_requests_per_group(self) -> None:
        class Groups(FakeGraph):
            def __call__(self, *args: str) -> Any:
                opts = dict(zip(args[::2], args[1::2], strict=False))
                if opts["--method"] == "get":
                    self.calls.append(("list", 1))
                    return {
                        "value": [
                            {"id": f"g{i}", "displayName": f"stss-pilot-{i}"} for i in range(7)
                        ]
                    }
                return super().__call__(*args)

        graph = Groups()
        groups = ar.fetch_groups("stss-pilot-", rest=graph)
        assert len(groups) == 7
        assert graph.calls == [("list", 1), ("batch", 20), ("batch", 1)]  # not 1 + 21 calls
