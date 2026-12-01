#!/usr/bin/env python3
"""Access review of the platform's Entra groups.

Entra ID Free has no access reviews, cannot show a user's last sign-in, and
keeps its audit log for 7 days. This script does the review from what the
platform has: the groups (found by their name prefix, which Terraform enforces)
and the platform's own telemetry (every chatbot turn logs a `turn_started`
record with the caller's object ID).

For every group named <prefix>*: its owners, its direct members (users and
nested team groups) and every user who gets access through it (transitively).
Flags, for a person to act on (removals go through the people files and a
pull request; this script never changes anything):

  disabled  the account is disabled: remove it from the people files
  inactive  no chatbot turn in --days days: still needed?
  guest     a guest account: confirm the person still needs access
  no owner  a group without owners: nobody can manage it

Writes <out>/report.md (also the GitHub job summary when run in Actions) and
<out>/snapshot.json, the full membership: kept by the workflow as an artifact,
it is the membership history Entra ID Free does not keep.

Needs az signed in (az login, or azure/login in the workflow) with Graph
Group.Read.All and User.Read.All, and Log Analytics Reader on the workspace for
the activity check. Run: make access-review, or .github/workflows/access-review.yml.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

GRAPH = "https://graph.microsoft.com/v1.0"
# Graph JSON batching: up to 20 requests per POST /$batch.
BATCH_SIZE = 20
# Retries of a throttled request (429) or batch, and the longest wait honored.
RETRIES = 3
MAX_RETRY_WAIT = 30.0
LOG_ANALYTICS = "https://api.loganalytics.io"
# Log Analytics keeps 30 days (modules/core retention_in_days).
MAX_DAYS = 30

ACTIVITY_QUERY = """
AppTraces
| where TimeGenerated > ago({days}d)
| where tostring(Properties.event_type) == "turn_started"
| extend CallerOid = tostring(Properties.caller_oid)
| where isnotempty(CallerOid)
| summarize LastSeen = max(TimeGenerated) by CallerOid
"""


# --- Model (pure: what the tests exercise) ---


@dataclass
class Group:
    id: str
    name: str
    description: str = ""
    owners: list[dict[str, str]] = field(default_factory=list)
    # Direct members: {"id", "name", "type": "user" | "group" | ...}.
    members: list[dict[str, str]] = field(default_factory=list)
    # Every user with access through the group: {"id", "name", "userType", "accountEnabled"}.
    users: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class UserAccess:
    id: str
    name: str
    guest: bool
    enabled: bool
    groups: list[str] = field(default_factory=list)
    last_seen: str | None = None


@dataclass
class Review:
    prefix: str
    days: int
    activity_known: bool
    generated: str
    groups: list[Group]
    users: dict[str, UserAccess]

    @property
    def disabled(self) -> list[UserAccess]:
        return sorted((u for u in self.users.values() if not u.enabled), key=_by_name)

    @property
    def inactive(self) -> list[UserAccess]:
        if not self.activity_known:
            return []
        return sorted(
            (u for u in self.users.values() if u.enabled and u.last_seen is None), key=_by_name
        )

    @property
    def guests(self) -> list[UserAccess]:
        return sorted((u for u in self.users.values() if u.guest), key=_by_name)

    @property
    def ownerless(self) -> list[Group]:
        return [g for g in self.groups if not g.owners]


def _by_name(u: UserAccess) -> tuple[str, str]:
    return (u.name.lower(), u.id)


def build_review(
    groups: list[Group],
    last_seen: dict[str, str] | None,
    *,
    prefix: str,
    days: int,
    now: datetime,
) -> Review:
    """Index users across groups and attach their last chatbot turn.

    last_seen None means the activity is unknown (no workspace): nobody is
    reported inactive.
    """
    users: dict[str, UserAccess] = {}
    for group in sorted(groups, key=lambda g: g.name):
        for u in group.users:
            access = users.get(u["id"])
            if access is None:
                access = users[u["id"]] = UserAccess(
                    id=u["id"],
                    name=u.get("name") or u["id"],
                    guest=(u.get("userType") or "Member") == "Guest",
                    enabled=u.get("accountEnabled") is not False,
                )
            if group.name not in access.groups:
                access.groups.append(group.name)
    for access in users.values():
        access.last_seen = (last_seen or {}).get(access.id)
    return Review(
        prefix=prefix,
        days=days,
        activity_known=last_seen is not None,
        generated=now.strftime("%Y-%m-%d %H:%M UTC"),
        groups=sorted(groups, key=lambda g: g.name),
        users=users,
    )


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _user_rows(users: list[UserAccess], with_seen: bool = False) -> list[str]:
    header = "| Name | Object ID | Groups |" + (" Last chatbot turn |" if with_seen else "")
    rule = "|---|---|---|" + ("---|" if with_seen else "")
    rows = [header, rule]
    for u in users:
        row = f"| {_cell(u.name)} | `{u.id}` | {_cell(', '.join(u.groups))} |"
        if with_seen:
            row += f" {u.last_seen or 'none'} |"
        rows.append(row)
    return rows


def render_markdown(review: Review) -> str:
    lines = [
        f"# Access review: groups {review.prefix}*",
        "",
        f"Generated {review.generated}. {len(review.groups)} groups, "
        f"{len(review.users)} users with access.",
        "",
        "Removals: edit the people files (infra/env/<stage>/people/) in a pull request, "
        "or ask the team's owner for team groups. This report changes nothing.",
        "",
        "## Findings",
        "",
    ]
    if not review.activity_known:
        lines += ["Activity unknown (no Log Analytics workspace): inactive users not checked.", ""]

    sections: list[tuple[str, str, list[str]]] = [
        (
            "Disabled accounts",
            "Remove them from the people files.",
            _user_rows(review.disabled) if review.disabled else [],
        ),
        (
            f"No chatbot turn in {review.days} days",
            "Still needed? Operators and document-only members may never chat.",
            _user_rows(review.inactive) if review.inactive else [],
        ),
        (
            "Guests",
            "Confirm each still needs access.",
            _user_rows(review.guests, with_seen=review.activity_known) if review.guests else [],
        ),
        (
            "Groups without owners",
            "Nobody can manage them: add an owner.",
            [f"- {_cell(g.name)} (`{g.id}`)" for g in review.ownerless],
        ),
    ]
    for title, advice, rows in sections:
        if rows:
            lines += [f"### {title}", "", advice, "", *rows, ""]
        else:
            lines += [f"### {title}", "", "None.", ""]

    lines += [
        "## Groups",
        "",
        "| Group | Owners | Direct members | Nested groups | Users with access |",
        "|---|---|---|---|---|",
    ]
    for g in review.groups:
        owners = ", ".join(o.get("name") or o["id"] for o in g.owners) or "none"
        nested = [m.get("name") or m["id"] for m in g.members if m.get("type") == "group"]
        lines.append(
            f"| {_cell(g.name)} | {_cell(owners)} | {len(g.members)} | "
            f"{_cell(', '.join(nested)) or 'none'} | {len(g.users)} |"
        )
    lines.append("")
    return "\n".join(lines)


def snapshot(review: Review) -> dict[str, Any]:
    return {
        "generated": review.generated,
        "prefix": review.prefix,
        "activity_days": review.days if review.activity_known else None,
        "groups": [
            {
                "id": g.id,
                "name": g.name,
                "owners": g.owners,
                "members": g.members,
                "users": [u["id"] for u in g.users],
            }
            for g in review.groups
        ],
        "users": {
            u.id: {
                "name": u.name,
                "guest": u.guest,
                "enabled": u.enabled,
                "groups": u.groups,
                "last_seen": u.last_seen,
            }
            for u in sorted(review.users.values(), key=_by_name)
        },
    }


# --- Azure (az rest) ---


Rest = Callable[..., Any]


def _az_rest(*args: str) -> Any:
    """az rest, retried when Graph throttles (az does not expose Retry-After)."""
    for attempt in range(1, RETRIES + 2):
        result = subprocess.run(
            ["az", "rest", "--only-show-errors", "--output", "json", *args],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            return json.loads(result.stdout or "null")
        throttled = "429" in result.stderr or "Too Many Requests" in result.stderr
        if not throttled or attempt > RETRIES:
            raise RuntimeError(f"az rest {' '.join(args[:4])}: {result.stderr.strip()}")
        time.sleep(min(2.0**attempt, MAX_RETRY_WAIT))
    raise AssertionError("unreachable")


def graph_all(url: str, rest: Rest = _az_rest) -> list[dict[str, Any]]:
    """Every page of a Graph collection."""
    items: list[dict[str, Any]] = []
    next_url: str | None = url
    while next_url:
        page = rest("--method", "get", "--url", next_url)
        items += page.get("value", [])
        next_url = page.get("@odata.nextLink")
    return items


def _retry_after(response: dict[str, Any]) -> float:
    headers = {k.lower(): v for k, v in (response.get("headers") or {}).items()}
    try:
        return float(headers.get("retry-after", 5))
    except (TypeError, ValueError):
        return 5.0


def graph_batch(
    urls: dict[str, str],
    rest: Rest = _az_rest,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, list[dict[str, Any]]]:
    """GET many Graph collections with JSON batching: key -> every item.

    `urls` maps a key to a URL relative to /v1.0 ("/groups/<id>/owners?..."). Up
    to 20 requests go in one POST /$batch instead of one call each. A request
    Graph throttles inside a batch (429) is sent again in a later batch, after
    the longest Retry-After it gave; further pages (@odata.nextLink) are
    fetched one by one.
    """
    results: dict[str, list[dict[str, Any]]] = {}
    pending = dict(urls)
    for attempt in range(1, RETRIES + 2):
        throttled: dict[str, str] = {}
        wait = 0.0
        keys = list(pending)
        for start in range(0, len(keys), BATCH_SIZE):
            chunk = keys[start : start + BATCH_SIZE]
            body = {
                "requests": [
                    {"id": str(i), "method": "GET", "url": pending[key]}
                    for i, key in enumerate(chunk)
                ]
            }
            reply = rest(
                "--method",
                "post",
                "--url",
                f"{GRAPH}/$batch",
                "--headers",
                "Content-Type=application/json",
                "--body",
                json.dumps(body),
            )
            for response in reply.get("responses", []):
                key = chunk[int(response["id"])]
                status = int(response.get("status", 0))
                if status == 429:
                    throttled[key] = pending[key]
                    wait = max(wait, _retry_after(response))
                    continue
                payload = response.get("body") or {}
                if status != 200:
                    error = payload.get("error", {}).get("message", status)
                    raise RuntimeError(f"Graph GET {pending[key]}: {error}")
                items = list(payload.get("value", []))
                if payload.get("@odata.nextLink"):
                    items += graph_all(payload["@odata.nextLink"], rest)
                results[key] = items
        if not throttled:
            return results
        if attempt > RETRIES:
            raise RuntimeError(f"Graph throttled {len(throttled)} requests after {RETRIES} retries")
        sleep(min(wait, MAX_RETRY_WAIT))
        pending = throttled
    return results


def _kind(obj: dict[str, Any]) -> str:
    return str(obj.get("@odata.type", "")).removeprefix("#microsoft.graph.")


def fetch_groups(prefix: str, rest: Rest = _az_rest) -> list[Group]:
    flt = urllib.parse.quote(f"startswith(displayName,'{prefix}')")
    raw = graph_all(
        f"{GRAPH}/groups?$filter={flt}&$select=id,displayName,description&$top=999", rest
    )
    # Owners, members and transitive members of every group: three requests per
    # group, sent 20 at a time ($batch), not one call each.
    urls: dict[str, str] = {}
    for g in raw:
        gid = g["id"]
        urls[f"{gid}/owners"] = f"/groups/{gid}/owners?$select=id,displayName&$top=999"
        urls[f"{gid}/members"] = f"/groups/{gid}/members?$select=id,displayName&$top=999"
        urls[f"{gid}/transitive"] = (
            f"/groups/{gid}/transitiveMembers?$select=id,displayName,userType,accountEnabled&$top=999"
        )
    found = graph_batch(urls, rest)
    groups = []
    for g in raw:
        gid = g["id"]
        owners = found[f"{gid}/owners"]
        members = found[f"{gid}/members"]
        transitive = found[f"{gid}/transitive"]
        groups.append(
            Group(
                id=gid,
                name=g.get("displayName") or gid,
                description=g.get("description") or "",
                owners=[{"id": o["id"], "name": o.get("displayName") or ""} for o in owners],
                members=[
                    {"id": m["id"], "name": m.get("displayName") or "", "type": _kind(m)}
                    for m in members
                ],
                users=[
                    {
                        "id": u["id"],
                        "name": u.get("displayName") or "",
                        "userType": u.get("userType"),
                        "accountEnabled": u.get("accountEnabled"),
                    }
                    for u in transitive
                    if _kind(u) == "user"
                ],
            )
        )
    return groups


def fetch_last_seen(workspace: str, days: int) -> dict[str, str]:
    body = json.dumps({"query": ACTIVITY_QUERY.format(days=days)})
    result = _az_rest(
        "--method",
        "post",
        "--url",
        f"{LOG_ANALYTICS}/v1/workspaces/{workspace}/query",
        "--resource",
        LOG_ANALYTICS,
        "--headers",
        "Content-Type=application/json",
        "--body",
        body,
    )
    rows = (result.get("tables") or [{}])[0].get("rows", [])
    return {str(oid): str(seen)[:16].replace("T", " ") for oid, seen in rows}


# --- CLI ---


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--prefix",
        default=os.environ.get("GROUP_NAME_PREFIX") or "stss-pilot-",
        help="group name prefix (GROUP_NAME_PREFIX; default stss-pilot-)",
    )
    parser.add_argument(
        "--workspace",
        default=os.environ.get("LAW_WORKSPACE_ID", ""),
        help='Log Analytics workspace ID (LAW_WORKSPACE_ID); "none" skips the activity check',
    )
    parser.add_argument("--days", type=int, default=MAX_DAYS, help="inactivity window (max 30)")
    parser.add_argument("--out", default="access-review", help="output directory")
    args = parser.parse_args(argv)

    days = max(1, min(args.days, MAX_DAYS))
    groups = fetch_groups(args.prefix)
    workspace = args.workspace.strip()
    last_seen = None if workspace in ("", "none") else fetch_last_seen(workspace, days)
    review = build_review(groups, last_seen, prefix=args.prefix, days=days, now=datetime.now(UTC))

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    report = render_markdown(review)
    (out / "report.md").write_text(report)
    (out / "snapshot.json").write_text(json.dumps(snapshot(review), indent=2) + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(report)
    print(
        f"{len(review.groups)} groups, {len(review.users)} users: "
        f"{len(review.disabled)} disabled, {len(review.inactive)} inactive, "
        f"{len(review.guests)} guests, {len(review.ownerless)} groups without owners. "
        f"Report: {out / 'report.md'}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
