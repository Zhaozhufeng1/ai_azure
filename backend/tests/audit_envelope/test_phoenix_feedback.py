"""Curator step 7: copy the ratings to Phoenix as trace annotations."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import feedback_traces as ft
import phoenix_feedback as pf
import pytest

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
ALICE = "11111111-1111-1111-1111-111111111111"
TRACE = "0af7651916cd43dd8448eb211c80319c"
PHOENIX = "https://phoenix.example"


def _row(
    turn: str = "t1",
    rating: str = "down",
    age: timedelta = timedelta(hours=1),
    **extra: Any,
) -> dict[str, Any]:
    return {
        "PartitionKey": turn,
        "RowKey": ALICE,
        "turn_id": turn,
        "caller_oid": ALICE,
        "conversation_id": "c1",
        "rating": rating,
        "rated_at": (NOW - age).timestamp(),
        "accepted_at": (NOW - age).timestamp(),
        "answer_sensitivity": "confidential",
        "trace_status": ft.COMPLETE,
        "trace_id": TRACE,
        "phoenix_status": ft.PENDING,
        **extra,
    }


class _Fake:
    def __init__(self, missing: set[str] = frozenset(), broken: bool = False) -> None:
        self.annotations: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self.blobs: dict[str, str] = {}
        self.missing = missing
        self.broken = broken

    def annotate(self, data: dict[str, Any]) -> None:
        if self.broken:
            raise RuntimeError("Phoenix is down")
        if data["trace_id"] in self.missing:
            raise pf.TraceNotFound(data["trace_id"])
        self.annotations.append(data)

    def read_trace_id(self, blob: str) -> str:
        return self.blobs.get(blob, "")

    def run(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        return pf.run(rows, self.annotate, self.updates.append, self.read_trace_id, PHOENIX, NOW)


def test_rating_becomes_the_traces_user_feedback_annotation() -> None:
    fake = _Fake()
    counts = fake.run([_row(rating="down")])

    assert counts[pf.SYNCED] == 1
    (sent,) = fake.annotations
    assert sent["trace_id"] == TRACE
    assert sent["name"] == "user_feedback"
    assert sent["annotator_kind"] == "HUMAN"
    assert sent["result"] == {"label": "down", "score": 0.0}
    assert sent["metadata"]["turn_id"] == "t1"
    # One annotation per user, without the user's object ID.
    assert sent["identifier"] == pf.user_identifier(ALICE)
    assert ALICE not in json.dumps(sent)
    (update,) = fake.updates
    assert update["phoenix_status"] == pf.SYNCED
    assert update["phoenix_trace_url"] == f"{PHOENIX}/redirects/traces/{TRACE}"


@pytest.mark.parametrize(("rating", "score"), [("up", 1.0), ("none", None)])
def test_scores(rating: str, score: float | None) -> None:
    fake = _Fake()
    fake.run([_row(rating=rating)])
    assert fake.annotations[0]["result"] == {"label": rating, "score": score}


def test_identifier_is_stable_per_user() -> None:
    assert pf.user_identifier(ALICE) == pf.user_identifier(ALICE)
    assert pf.user_identifier(ALICE) != pf.user_identifier("someone-else")


def test_trace_id_read_from_the_trace_blob_of_older_rows() -> None:
    fake = _Fake()
    fake.blobs[f"{ALICE}/t1.trace.json"] = TRACE
    fake.run([_row(trace_id="", trace_blob=f"{ALICE}/t1.trace.json")])
    assert fake.annotations[0]["trace_id"] == TRACE
    assert fake.updates[0]["trace_id"] == TRACE


def test_turn_without_its_envelope_waits() -> None:
    fake = _Fake()
    counts = fake.run([_row(trace_status=ft.PENDING)])
    assert counts[pf.PENDING] == 1
    assert fake.annotations == [] and fake.updates == []


def test_trace_not_in_phoenix_waits_a_day_then_is_missing() -> None:
    fake = _Fake(missing={TRACE})
    counts = fake.run([_row(age=timedelta(hours=2))])
    assert counts[pf.PENDING] == 1 and fake.updates == []

    counts = fake.run([_row(age=timedelta(days=2))])
    assert counts[pf.MISSING] == 1
    assert fake.updates[0]["phoenix_status"] == pf.MISSING


def test_failure_leaves_the_row_pending_for_the_next_run() -> None:
    fake = _Fake(broken=True)
    counts = fake.run([_row(), _row(turn="t2")])
    assert counts["failed"] == 2
    assert fake.updates == []


def test_skipped_without_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FEEDBACK_TABLE_ENDPOINT", "https://state.table.core.windows.net")
    monkeypatch.setenv("PHOENIX_URL", PHOENIX)
    monkeypatch.setenv("PHOENIX_API_KEY", pf.API_KEY_PLACEHOLDER)
    assert pf.run_from_environment(NOW) is None
    monkeypatch.delenv("PHOENIX_URL")
    monkeypatch.setenv("PHOENIX_API_KEY", "key")
    assert pf.run_from_environment(NOW) is None


def test_links_use_the_public_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """The API is Phoenix's internal ingress; people open it through Front Door."""
    monkeypatch.delenv("PHOENIX_PUBLIC_URL", raising=False)
    assert pf.link_base("https://phoenix.internal.example") == "https://phoenix.internal.example"
    monkeypatch.setenv("PHOENIX_PUBLIC_URL", PHOENIX)
    assert pf.link_base("https://phoenix.internal.example") == PHOENIX
    assert pf.trace_url(pf.link_base("x"), TRACE) == f"{PHOENIX}/redirects/traces/{TRACE}"


def test_envelope_step_keeps_the_trace_id() -> None:
    """Step 5 stores the envelope's TraceId on the row for this step."""
    envelope = {"TurnId": "t1", "CallerOid": ALICE, "TraceId": TRACE}
    rows = [
        {
            "PartitionKey": "t1",
            "RowKey": ALICE,
            "turn_id": "t1",
            "caller_oid": ALICE,
            "accepted_at": (NOW - timedelta(hours=1)).timestamp(),
            "trace_status": ft.PENDING,
        }
    ]
    updates: list[dict[str, Any]] = []
    ft.run(rows, lambda q, e: [envelope], lambda n, c: None, updates.append, NOW)
    assert updates[0]["trace_id"] == TRACE
