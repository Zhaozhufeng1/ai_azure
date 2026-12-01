"""Curator logic that runs without Azure: windows, query text, record shaping."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import curator
import pytest


def test_window_ends_lag_before_now() -> None:
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    start, end = curator.curation_window(now, timedelta(minutes=15), timedelta(hours=2))
    assert end == datetime(2026, 11, 1, 11, 45, tzinfo=UTC)
    assert start == datetime(2026, 11, 1, 9, 45, tzinfo=UTC)


def test_query_skips_turns_already_stored() -> None:
    query = curator.build_query(
        datetime(2026, 11, 1, 9, 0, tzinfo=UTC),
        datetime(2026, 11, 1, 11, 0, tzinfo=UTC),
        "StssTurnEnvelopes",
    )
    assert query.startswith(
        "StssTurnEnvelopes(datetime(2026-11-01T09:00:00+00:00), datetime(2026-11-01T11:00:00+00:00))"
    )
    assert "join kind=leftanti" in query
    assert "StssTurnEnvelope_CL" in query


def test_record_parses_dynamic_text_and_stamps_curation() -> None:
    curated = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    row = {
        "TurnId": "t1",
        "StartedAt": datetime(2026, 11, 1, 11, 0, tzinfo=UTC),
        "Spans": json.dumps([{"name": "llm.chat"}]),
        "Agents": ["stss-pilot.supervisor"],
        "TotalTokens": 10,
    }
    record = curator.to_record(row, curated)
    assert record["Spans"] == [{"name": "llm.chat"}]
    assert record["Agents"] == ["stss-pilot.supervisor"]
    assert record["StartedAt"] == "2026-11-01T11:00:00+00:00"
    assert record["CuratedAt"] == "2026-11-01T12:00:00+00:00"
    assert record["CuratorVersion"] == curator.CURATOR_VERSION
    assert record["TruncatedColumns"] == []


def test_oversized_lists_are_trimmed_and_flagged() -> None:
    spans = [{"name": f"span-{i}", "attributes": {"pad": "x" * 200}} for i in range(1000)]
    record = curator.fit_columns({"Spans": spans, "AppLogs": [{"m": "small"}]})
    kept = len(record["Spans"])
    assert 0 < kept < 1000
    assert record["Spans"] == spans[:kept]
    assert len(json.dumps(record["Spans"]).encode()) <= curator.MAX_COLUMN_BYTES
    # As many as fit: one more would not.
    assert len(json.dumps(spans[: kept + 1]).encode()) > curator.MAX_COLUMN_BYTES
    assert record["TruncatedColumns"] == [f"Spans:{kept}/1000"]
    assert record["AppLogs"] == [{"m": "small"}]


def test_oversized_text_is_trimmed() -> None:
    record = curator.fit_columns({"AnswerRedacted": "é" * 40_000})
    assert len(record["AnswerRedacted"].encode()) <= curator.MAX_COLUMN_BYTES
    assert record["TruncatedColumns"] == ["AnswerRedacted"]


def test_dry_run_prints_and_uploads_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LOG_ANALYTICS_WORKSPACE_ID", "ws")
    seen: dict[str, str] = {}

    def fake_query(workspace: str, query: str, start: datetime) -> list[dict]:
        seen["query"] = query
        return [{"TurnId": "t1", "Spans": "[]"}]

    monkeypatch.setattr(curator, "query_envelopes", fake_query)
    monkeypatch.setattr(curator, "upload", lambda records: pytest.fail("uploaded"))
    assert curator.main(["--dry-run"]) == 0
    printed = json.loads(capsys.readouterr().out.strip())
    assert printed["TurnId"] == "t1"
    assert seen["query"].startswith("StssTurnEnvelopes(")


def test_run_uploads_new_envelopes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_ANALYTICS_WORKSPACE_ID", "ws")
    monkeypatch.setattr(curator, "query_envelopes", lambda *a: [{"TurnId": "t1"}, {"TurnId": "t2"}])
    uploaded: list[list[dict]] = []
    monkeypatch.setattr(curator, "upload", uploaded.append)
    assert curator.main([]) == 0
    assert [r["TurnId"] for r in uploaded[0]] == ["t1", "t2"]


def test_nothing_to_upload_makes_no_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_ANALYTICS_WORKSPACE_ID", "ws")
    monkeypatch.setattr(curator, "query_envelopes", lambda *a: [])
    monkeypatch.setattr(curator, "upload", lambda records: pytest.fail("uploaded"))
    assert curator.main([]) == 0
