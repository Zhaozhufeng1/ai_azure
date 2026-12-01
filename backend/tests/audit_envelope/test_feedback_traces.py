"""Curator step 5: attach rated turns' audit envelopes to their rating records."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import feedback_traces as ft

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
ALICE = "11111111-1111-1111-1111-111111111111"
BOB = "22222222-2222-2222-2222-222222222222"


def _row(turn: str, oid: str = ALICE, age: timedelta = timedelta(hours=1)) -> dict[str, Any]:
    return {
        "PartitionKey": turn,
        "RowKey": oid,
        "turn_id": turn,
        "caller_oid": oid,
        "accepted_at": (NOW - age).timestamp(),
        "trace_status": ft.PENDING,
    }


def _envelope(turn: str, oid: str = ALICE) -> dict[str, Any]:
    return {
        "TurnId": turn,
        "CallerOid": oid,
        "RoutedTo": "hr,research",
        "Spans": json.dumps([{"name": "supervisor.route"}]),
        "StartedAt": NOW - timedelta(minutes=50),
        "TenantId": "workspace-tenant",
    }


class _Fake:
    def __init__(self, envelopes: list[dict[str, Any]]) -> None:
        self.envelopes = envelopes
        self.queries: list[tuple[str, datetime]] = []
        self.blobs: dict[str, bytes] = {}
        self.updates: list[dict[str, Any]] = []

    def query(self, text: str, earliest: datetime) -> list[dict[str, Any]]:
        self.queries.append((text, earliest))
        return self.envelopes

    def run(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        return ft.run(rows, self.query, self.blobs.__setitem__, self.updates.append, NOW)


def test_query_reads_the_stored_envelopes_per_user() -> None:
    query = ft.build_query(["t2", "t1", "t1"])
    assert query.startswith('StssTurnEnvelope_CL\n| where TurnId in (dynamic(["t1", "t2"]))')
    assert "by TurnId, CallerOid" in query


def test_found_envelope_is_copied_and_the_row_completed() -> None:
    fake = _Fake([_envelope("t1")])

    counts = fake.run([_row("t1")])

    assert counts == {ft.COMPLETE: 1, ft.MISSING: 0, ft.PENDING: 0}
    trace = json.loads(fake.blobs[f"{ALICE}/t1.trace.json"])
    assert trace["RoutedTo"] == "hr,research"
    assert trace["Spans"] == [{"name": "supervisor.route"}]
    assert trace["StartedAt"] == (NOW - timedelta(minutes=50)).isoformat()
    assert "TenantId" not in trace
    assert fake.updates == [
        {
            "PartitionKey": "t1",
            "RowKey": ALICE,
            "trace_status": ft.COMPLETE,
            "trace_at": NOW.timestamp(),
            "trace_blob": f"{ALICE}/t1.trace.json",
        }
    ]


def test_not_yet_curated_stays_pending() -> None:
    fake = _Fake([])
    counts = fake.run([_row("t1", age=timedelta(minutes=10))])
    assert counts[ft.PENDING] == 1
    assert fake.updates == [] and fake.blobs == {}


def test_no_envelope_after_a_day_is_missing() -> None:
    fake = _Fake([])
    fake.run([_row("t1", age=timedelta(days=2))])
    assert [u["trace_status"] for u in fake.updates] == [ft.MISSING]
    assert "trace_blob" not in fake.updates[0]


def test_same_turn_id_of_another_user_is_not_copied() -> None:
    """A client can reuse a turn ID: the envelope must be the rater's own."""
    fake = _Fake([_envelope("t1", BOB)])
    counts = fake.run([_row("t1", ALICE)])
    assert counts[ft.PENDING] == 1
    assert fake.blobs == {}


def test_query_covers_the_oldest_turn_and_skips_invalid_ids() -> None:
    fake = _Fake([])
    fake.run([_row("t1", age=timedelta(hours=1)), _row("t2", age=timedelta(hours=5)), _row("x'y")])
    ((text, earliest),) = fake.queries
    assert earliest == NOW - timedelta(hours=5)
    assert "x'y" not in text


def test_not_configured_is_skipped(monkeypatch: Any) -> None:
    monkeypatch.delenv("FEEDBACK_TABLE_ENDPOINT", raising=False)
    assert ft.run_from_environment(lambda q, e: [], NOW) is None
