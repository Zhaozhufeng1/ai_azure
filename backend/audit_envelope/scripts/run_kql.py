"""Run the envelope KQL against a Log Analytics workspace with the Azure CLI.

Checks the queries before (or without) deploying them as workspace functions:

    python backend/audit_envelope/scripts/run_kql.py --workspace <customer-id> --hours 24
    python backend/audit_envelope/scripts/run_kql.py --workspace <id> --hours 48 --synthetic

--synthetic replaces the turn events with ones derived from the supervisor's
"Task ... from" / "Task ... answered" logs (TurnId = trace ID), so the joins
can be checked on data recorded before turn events existed.

Needs `az login`, the log-analytics CLI extension and Log Analytics Reader.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

# The Terraform module deploys this file as the workspace function.
REPO = Path(__file__).resolve().parents[3]
KQL = REPO / "infra" / "modules" / "audit_envelope" / "kql" / "turn_envelopes.kql"

BEGIN = "// ---- turn events (begin) ----"
END = "// ---- turn events (end) ----"

SYNTHETIC_EVENTS = """let turnEvents = AppTraces
    | where TimeGenerated between (rowsFrom .. rowsTo)
    | where AppRoleName == "stss-pilot.supervisor"
    | where tostring(Properties.event_category) == "conversation" and Message startswith "Task "
    | extend TurnId = OperationId,
             EventType = iff(Message endswith " answered", "turn_completed", "turn_started")
    | extend Properties = bag_merge(Properties, bag_pack("agent", "supervisor", "outcome",
             iff(EventType == "turn_completed", "completed", "")));
"""


def build_query(start: datetime, end: datetime, synthetic: bool) -> str:
    body = KQL.read_text()
    if synthetic:
        head, rest = body.split(BEGIN, 1)
        _, tail = rest.split(END, 1)
        body = head + SYNTHETIC_EVENTS + tail
    return (
        f"let start = datetime({start.isoformat()});\n"
        f"let end = datetime({end.isoformat()});\n" + body
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workspace", required=True, help="Log Analytics workspace (customer) ID")
    parser.add_argument(
        "--hours", type=float, default=24, help="Turns that ended in the last N hours"
    )
    parser.add_argument("--synthetic", action="store_true", help="Derive turns from older logs")
    parser.add_argument("--full", action="store_true", help="Print whole envelopes")
    args = parser.parse_args()

    end = datetime.now(UTC)
    start = end - timedelta(hours=args.hours)
    query = build_query(start, end, args.synthetic)
    result = subprocess.run(
        [
            "az",
            "monitor",
            "log-analytics",
            "query",
            "-w",
            args.workspace,
            "--analytics-query",
            query,
            "--timespan",
            f"PT{int(args.hours) + 1}H",
            "-o",
            "json",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(result.stderr, file=sys.stderr)
        return 1
    rows = json.loads(result.stdout)
    print(f"{len(rows)} envelope(s)")
    for row in rows:
        row.pop("TableName", None)
        if args.full:
            print(json.dumps(row, indent=2))
            continue
        summary = {k: v for k, v in row.items() if not str(v).startswith(("[", "{"))}
        lists = {k: len(json.loads(v)) for k, v in row.items() if str(v).startswith("[")}
        print(json.dumps({**summary, "lists": lists}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
