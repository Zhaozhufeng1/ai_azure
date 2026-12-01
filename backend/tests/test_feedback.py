"""Answer ratings (thumbs up / down), kept after the conversation is deleted.

- feedback_store.py: the kept row (rating, user, redacted question and
  answer), the record blob (the turn's agent workflow, redacted, and every
  rating change), isolation
  by user, kept through delete, Forget everything and the purge
- PUT /conversations/{id}/turns/{turn}/feedback, end to end with the inbox worker
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from stss_shared import conversation_store as store
from stss_shared import feedback_store as feedback
from stss_shared import labels
from stss_shared.auth import CallerContext

from tests.test_conversation_history import (  # noqa: F401  (_env: the label settings)
    ALICE,
    BOB,
    DAY,
    _env,
    _record,
    _RouteHarness,
)


def _caller(oid: str = ALICE) -> CallerContext:
    names = {ALICE: ("Alice Example", "alice@example.com"), BOB: ("Bob Example", "bob@example.com")}
    name, username = names[oid]
    return CallerContext(subject=oid, name=name, oid=oid, username=username)


def _rate(oid: str, conv: str, turn: str, rating: str | None, now: float | None = None) -> Any:
    return asyncio.run(feedback.rate_turn(_caller(oid), conv, turn, rating, now=now))


def _row(oid: str, turn: str) -> dict[str, Any]:
    return feedback._rows[(turn, oid)]


def _record_blob(oid: str, turn: str) -> dict[str, Any]:
    found = asyncio.run(feedback.record(oid, turn))
    assert found is not None
    return found


def _record_with_steps(oid: str, conv: str, turn: str, when: float) -> None:
    asyncio.run(
        store.record_turn(
            oid=oid,
            conversation_id=conv,
            turn_id=turn,
            accepted_at=when,
            prompt="What is the PTO policy?",
            answer="Combined: 25 days.",
            answer_labels=labels.Labels("supervisor", ("grp-hr-admins",), "restricted"),
            replies=[
                store.AgentReply(
                    "hr",
                    "PTO policy?",
                    "HR says 25 days.",
                    labels.Labels("hr", ("grp-hr-admins",), "restricted"),
                ),
                store.AgentReply("research", "PTO law?", "Web says 20.", labels.Labels("research")),
            ],
            memories=["Works in Paris"],
            now=when,
        )
    )


class TestFeedbackStore:
    def test_kept_row_has_the_user_question_and_answer(self) -> None:
        now = time.time()
        _record_with_steps(ALICE, "conv-a", "t1", now)

        kept = _rate(ALICE, "conv-a", "t1", "down", now=now + 5)
        row = _row(ALICE, "t1")

        assert kept is not None and kept["rating"] == "down"
        assert row["caller_oid"] == ALICE
        assert row["caller_name"] == "Alice Example"
        assert row["caller_username"] == "alice@example.com"
        assert row["conversation_id"] == "conv-a"
        assert row["question_redacted"] == "What is the PTO policy?"
        assert row["answer_redacted"] == "Combined: 25 days."
        assert row["answer_sensitivity"] == "restricted"
        assert row["accepted_at"] == now
        assert row["rated_at"] == now + 5
        assert row["record_blob"] == f"{ALICE}/t1.record.json"
        # The curator adds the turn's audit envelope later, then copies the
        # rating to Phoenix.
        assert row["trace_status"] == feedback.PENDING
        assert row["phoenix_status"] == feedback.PENDING

    def test_record_has_the_agent_workflow(self) -> None:
        now = time.time()
        _record_with_steps(ALICE, "conv-a", "t1", now)
        _rate(ALICE, "conv-a", "t1", "up", now=now + 5)

        record = _record_blob(ALICE, "t1")

        assert record["user"] == {
            "oid": ALICE,
            "name": "Alice Example",
            "username": "alice@example.com",
        }
        assert record["question_redacted"] == "What is the PTO policy?"
        assert record["answer_labels"]["document_groups"] == ["grp-hr-admins"]
        assert record["memories_redacted"] == ["Works in Paris"]
        assert [
            (s["agent"], s["question_redacted"], s["answer_redacted"]) for s in record["steps"]
        ] == [
            ("hr", "PTO policy?", "HR says 25 days."),
            ("research", "PTO law?", "Web says 20."),
        ]
        assert record["steps"][0]["labels"]["sensitivity"] == "restricted"
        assert record["ratings"] == [{"rating": "up", "rated_at": now + 5}]

    def test_kept_text_is_redacted(self) -> None:
        """Emails, phone numbers and the like are masked everywhere in the kept copy."""
        now = time.time()
        asyncio.run(
            store.record_turn(
                oid=ALICE,
                conversation_id="conv-a",
                turn_id="t1",
                accepted_at=now,
                prompt="Mail jane.doe@example.com or call 555-123-4567",
                answer="Her SSN is 123-45-6789.",
                answer_labels=labels.Labels("supervisor"),
                replies=[
                    store.AgentReply(
                        "hr", "jane.doe@example.com?", "SSN 123-45-6789", labels.Labels("hr")
                    )
                ],
                memories=["Phone 555-123-4567"],
                now=now,
            )
        )
        _rate(ALICE, "conv-a", "t1", "down")

        row = _row(ALICE, "t1")
        record = _record_blob(ALICE, "t1")
        kept = " ".join(
            [
                row["question_redacted"],
                row["answer_redacted"],
                record["question_redacted"],
                record["answer_redacted"],
                *record["memories_redacted"],
                *(s["question_redacted"] + s["answer_redacted"] for s in record["steps"]),
            ]
        )
        assert row["question_redacted"] == "Mail [EMAIL] or call [PHONE]"
        assert row["answer_redacted"] == "Her SSN is [SSN]."
        for secret in ("jane.doe@example.com", "555-123-4567", "123-45-6789"):
            assert secret not in kept
            assert secret not in json.dumps(record)
        # No unredacted copy under the old names.
        assert not {"question", "answer"} & set(row) and not {"question", "answer"} & set(record)
        # The user's own history keeps what they saw.
        _, turns = asyncio.run(store.get_conversation(ALICE, "conv-a", now=now))
        assert turns[0]["prompt"].startswith("Mail jane.doe@example.com")

    def test_long_text_is_kept_whole(self) -> None:
        """Redacted, not cut to the 8,000-character log limit."""
        now = time.time()
        _record(ALICE, "conv-a", "t1", when=now, prompt="x" * 20_000)
        _rate(ALICE, "conv-a", "t1", "up")
        assert _row(ALICE, "t1")["question_redacted"] == "x" * 20_000

    def test_rating_shows_on_the_turn(self) -> None:
        now = time.time()
        _record(ALICE, "conv-a", "t1", when=now)
        _rate(ALICE, "conv-a", "t1", "up")
        _, turns = asyncio.run(store.get_conversation(ALICE, "conv-a", now=now))
        assert turns[0]["rating"] == "up"
        assert turns[0]["prompt"] == "Q"

    def test_every_change_is_kept(self) -> None:
        now = time.time()
        _record(ALICE, "conv-a", "t1", when=now)
        _rate(ALICE, "conv-a", "t1", "up", now=now + 1)
        _rate(ALICE, "conv-a", "t1", "down", now=now + 2)
        _rate(ALICE, "conv-a", "t1", None, now=now + 3)

        _, turns = asyncio.run(store.get_conversation(ALICE, "conv-a", now=now))
        row = _row(ALICE, "t1")
        record = _record_blob(ALICE, "t1")

        assert turns[0]["rating"] is None
        # A clear is kept as "none": the row and its history stay.
        assert row["rating"] == feedback.NO_RATING
        assert row["first_rated_at"] == now + 1
        assert [r["rating"] for r in record["ratings"]] == ["up", "down", "none"]

    def test_curator_progress_survives_a_new_rating(self) -> None:
        now = time.time()
        _record(ALICE, "conv-a", "t1", when=now)
        _rate(ALICE, "conv-a", "t1", "up")
        feedback._rows[("t1", ALICE)].update(
            trace_status=feedback.COMPLETE,
            trace_blob=f"{ALICE}/t1.trace.json",
            trace_at=now,
            trace_id="0af7651916cd43dd8448eb211c80319c",
            phoenix_status="synced",
        )

        _rate(ALICE, "conv-a", "t1", "down")

        row = _row(ALICE, "t1")
        assert row["trace_status"] == feedback.COMPLETE
        assert row["trace_blob"] == f"{ALICE}/t1.trace.json"
        assert row["trace_id"] == "0af7651916cd43dd8448eb211c80319c"
        # The new rating goes to Phoenix again (curator step 6).
        assert row["phoenix_status"] == feedback.PENDING

    def test_only_the_owner_can_rate(self) -> None:
        _record(ALICE, "conv-a", "t1", when=time.time())

        assert _rate(BOB, "conv-a", "t1", "down") is None
        assert _rate(ALICE, "conv-a", "missing", "up") is None
        assert _rate(ALICE, "bad|id", "t1", "up") is None
        assert feedback._rows == {} and feedback._blobs == {}

    def test_same_turn_id_from_two_users_stays_separate(self) -> None:
        """A client reusing someone else's turn ID cannot overwrite their rating."""
        now = time.time()
        _record(ALICE, "conv-x", "t1", when=now, prompt="Alice asks")
        _record(BOB, "conv-x", "t1", when=now, prompt="Bob asks")
        _rate(ALICE, "conv-x", "t1", "up")
        _rate(BOB, "conv-x", "t1", "down")

        assert (_row(ALICE, "t1")["rating"], _row(ALICE, "t1")["question_redacted"]) == (
            "up",
            "Alice asks",
        )
        assert (_row(BOB, "t1")["rating"], _row(BOB, "t1")["question_redacted"]) == (
            "down",
            "Bob asks",
        )
        assert _record_blob(BOB, "t1")["user"]["username"] == "bob@example.com"

    def test_invalid_rating_is_refused(self) -> None:
        _record(ALICE, "conv-a", "t1", when=time.time())
        with pytest.raises(ValueError):
            _rate(ALICE, "conv-a", "t1", "meh")

    def test_kept_after_delete_forget_everything_and_purge(self) -> None:
        now = time.time()
        _record(ALICE, "conv-1", "t1", when=now)
        _record(ALICE, "conv-2", "t2", when=now)
        _record(BOB, "conv-3", "t3", when=now - 91 * DAY)
        _rate(ALICE, "conv-1", "t1", "up")
        _rate(ALICE, "conv-2", "t2", "down")
        _rate(BOB, "conv-3", "t3", "down")

        asyncio.run(store.delete_conversation(ALICE, "conv-1"))
        asyncio.run(store.delete_conversations(ALICE, store.ALL))
        asyncio.run(store.purge_expired(now=now))

        assert store._memory == {}
        kept = asyncio.run(feedback.ratings())
        assert sorted((r["turn_id"], r["rating"], r["question_redacted"]) for r in kept) == [
            ("t1", "up", "Q"),
            ("t2", "down", "Q"),
            ("t3", "down", "Q"),
        ]
        assert _record_blob(BOB, "t3")["question_redacted"] == "Q"

    def test_record_written_by_someone_else_meanwhile_is_reread(self) -> None:
        now = time.time()
        _record(ALICE, "conv-a", "t1", when=now)
        _rate(ALICE, "conv-a", "t1", "up", now=now + 1)
        real_put = feedback._put_blob
        calls = 0

        async def _first_loses(name: str, content: bytes, etag: str | None) -> bool:
            nonlocal calls
            calls += 1
            if calls == 1:
                # Another rating lands between this one's read and write.
                await real_put(name, b'{"ratings": [{"rating": "down", "rated_at": 0}]}', etag)
                return False
            return await real_put(name, content, etag)

        with patch.object(feedback, "_put_blob", _first_loses):
            _rate(ALICE, "conv-a", "t1", None, now=now + 2)

        assert [r["rating"] for r in _record_blob(ALICE, "t1")["ratings"]] == ["down", "none"]

    def test_failed_keep_leaves_the_turn_unrated(self) -> None:
        now = time.time()
        _record(ALICE, "conv-a", "t1", when=now)
        with (
            patch.object(feedback, "_put_blob", AsyncMock(return_value=False)),
            pytest.raises(feedback.FeedbackStoreError),
        ):
            _rate(ALICE, "conv-a", "t1", "up")

        _, turns = asyncio.run(store.get_conversation(ALICE, "conv-a", now=now))
        assert turns[0]["rating"] is None
        assert feedback._rows == {}


class TestFeedbackRoutes(_RouteHarness):
    """PUT /conversations/{id}/turns/{turn}/feedback."""

    def _turn_id(self, client: TestClient, conv: str) -> str:
        return client.get(f"/conversations/{conv}").json()["turns"][0]["turnId"]

    def test_rate_and_reopen(self, inbox: Any, caplog: pytest.LogCaptureFixture) -> None:
        with self._client() as client:
            self._ask(client, inbox, "What is PTO?", "conv-1", self._hr_and_research)
            turn = self._turn_id(client, "conv-1")
            with caplog.at_level("INFO", logger="stss_shared.agent_app"):
                resp = client.put(
                    f"/conversations/conv-1/turns/{turn}/feedback", json={"rating": "down"}
                )
            reopened = client.get("/conversations/conv-1").json()

        assert resp.status_code == 200
        assert resp.json() == {"turnId": turn, "rating": "down"}
        assert reopened["turns"][0]["rating"] == "down"
        event = next(r for r in caplog.records if getattr(r, "event_type", "") == "turn_feedback")
        assert event.turn_id == turn
        assert event.conversation_id == "conv-1"
        assert event.rating == "down"
        assert event.caller_oid == ALICE
        # The log event stays free of text; the kept row has it.
        assert "What is PTO?" not in event.getMessage()

    def test_kept_with_the_workflow(self, inbox: Any) -> None:
        with self._client() as client:
            self._ask(client, inbox, "What is PTO?", "conv-1", self._hr_and_research)
            turn = self._turn_id(client, "conv-1")
            client.put(f"/conversations/conv-1/turns/{turn}/feedback", json={"rating": "up"})

        row = _row(ALICE, turn)
        assert (row["caller_name"], row["question_redacted"]) == ("User", "What is PTO?")
        assert row["answer_redacted"] == "Combined: What is PTO?"
        steps = _record_blob(ALICE, turn)["steps"]
        assert [(s["agent"], s["answer_redacted"]) for s in steps] == [
            ("hr", "HR says"),
            ("research", "Web says"),
        ]

    def test_clear(self, inbox: Any) -> None:
        with self._client() as client:
            self._ask(client, inbox, "What is PTO?", "conv-1", self._hr_and_research)
            turn = self._turn_id(client, "conv-1")
            client.put(f"/conversations/conv-1/turns/{turn}/feedback", json={"rating": "up"})
            resp = client.put(f"/conversations/conv-1/turns/{turn}/feedback", json={"rating": None})
            reopened = client.get("/conversations/conv-1").json()

        assert resp.json() == {"turnId": turn, "rating": None}
        assert reopened["turns"][0]["rating"] is None
        assert _row(ALICE, turn)["rating"] == feedback.NO_RATING

    def test_someone_elses_turn_is_not_found(self, inbox: Any) -> None:
        with self._client() as client:
            self._ask(client, inbox, "What is PTO?", "conv-1", self._hr_and_research)
            turn = self._turn_id(client, "conv-1")
            self.caller = BOB
            resp = client.put(
                f"/conversations/conv-1/turns/{turn}/feedback", json={"rating": "down"}
            )

        assert resp.status_code == 404
        assert feedback._rows == {}

    def test_rating_is_validated(self, inbox: Any) -> None:
        with self._client() as client:
            self._ask(client, inbox, "What is PTO?", "conv-1", self._hr_and_research)
            turn = self._turn_id(client, "conv-1")
            bad = client.put(f"/conversations/conv-1/turns/{turn}/feedback", json={"rating": "meh"})
            missing = client.put(f"/conversations/conv-1/turns/{turn}/feedback", json={})

        assert bad.status_code == 422
        assert missing.status_code == 422

    def test_kept_after_the_conversation_is_deleted(self, inbox: Any) -> None:
        with self._client() as client:
            self._ask(client, inbox, "What is PTO?", "conv-1", self._hr_and_research)
            turn = self._turn_id(client, "conv-1")
            client.put(f"/conversations/conv-1/turns/{turn}/feedback", json={"rating": "up"})
            client.delete("/conversations/conv-1")
            gone = client.get("/conversations/conv-1")

        assert gone.status_code == 404
        kept = asyncio.run(feedback.ratings())
        assert [(r["turn_id"], r["rating"], r["question_redacted"]) for r in kept] == [
            (turn, "up", "What is PTO?")
        ]

    @pytest.mark.parametrize(
        "error", [feedback.FeedbackStoreError("down"), store.ConversationStoreError("down")]
    )
    def test_store_unavailable_is_503(self, error: Exception) -> None:
        with (
            patch(
                "stss_shared.agent_app.feedback_store.rate_turn",
                new_callable=AsyncMock,
                side_effect=error,
            ),
            self._client() as client,
        ):
            resp = client.put("/conversations/c/turns/t/feedback", json={"rating": "up"})

        assert resp.status_code == 503
