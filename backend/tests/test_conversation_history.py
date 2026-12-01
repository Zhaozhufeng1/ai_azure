"""Conversation history per user (plan phase 1: docs/plans/conversation-history-and-memory.md).

- labels.py: labels of a specialist's reply and of the combined answer
- conversation_store.py: windows, isolation by partition, delete, purge
- the entry agent's /conversations routes, end to end with the inbox worker:
  only the caller's own history is ever listed, read or deleted
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from stss_shared import conversation_store as store
from stss_shared import labels
from stss_shared.a2a import AgentCard, AgentSkill
from stss_shared.agent_app import create_agent_app
from stss_shared.content_safety import ModerationResult, ModerationSeverity

from tests.conftest import user_token

DAY = 86_400
CARD = AgentCard(
    name="test-agent",
    description="A test agent.",
    url="/",
    skills=[AgentSkill(id="t", name="T", description="T")],
)
SAFE = ModerationResult(approved=True, severity=ModerationSeverity.SAFE, reason="", categories=[])
UNSAFE = ModerationResult(
    approved=False, severity=ModerationSeverity.HIGH, reason="blocked", categories=["Hate"]
)
ALICE = "11111111-1111-1111-1111-111111111111"
BOB = "22222222-2222-2222-2222-222222222222"


@pytest.fixture(autouse=True)
def _env(clean_env: None) -> Any:  # noqa: ARG001
    os.environ["DOCUMENT_GROUP_SENSITIVITY"] = '{"grp-hr-admins": "restricted"}'
    os.environ["AGENT_LABEL_POLICY"] = (
        '{"hr": {"default": "confidential", "max": "restricted"},'
        ' "research": {"default": "general", "max": "general"}}'
    )
    from stss_shared.config import get_settings

    get_settings.cache_clear()
    labels.reset_cache()
    yield
    get_settings.cache_clear()
    labels.reset_cache()


def _record(oid: str, conv: str, turn: str, *, when: float, prompt: str = "Q") -> None:
    asyncio.run(
        store.record_turn(
            oid=oid,
            conversation_id=conv,
            turn_id=turn,
            accepted_at=when,
            prompt=prompt,
            answer="A",
            answer_labels=labels.Labels("supervisor"),
            replies=[],
            now=when,
        )
    )


# --- Labels -------------------------------------------------------------------


class TestLabels:
    def test_research_reply_is_general(self) -> None:
        assert labels.label_reply("research", []) == labels.Labels("research", (), "general")

    def test_hr_reply_from_public_documents_gets_the_agent_default(self) -> None:
        got = labels.label_reply("hr", ["public"])
        assert got == labels.Labels("hr", (), "confidential")

    def test_group_sensitivity_raises_the_label(self) -> None:
        got = labels.label_reply("hr", ["grp-hr-admins", "grp-mgr", "public"])
        assert got.document_groups == ("grp-hr-admins", "grp-mgr")
        assert got.sensitivity == "restricted"

    def test_unknown_groups_fail_closed(self) -> None:
        """A reply that did not report its documents gets the agent's maximum."""
        assert labels.label_reply("hr", None).sensitivity == "restricted"
        assert labels.label_reply("research", None).sensitivity == "general"

    def test_unknown_agent_fails_closed(self) -> None:
        assert labels.label_reply("finance", None).sensitivity == "restricted"

    def test_combined_answer_carries_the_union(self) -> None:
        hr = labels.label_reply("hr", ["grp-hr-admins"])
        research = labels.label_reply("research", [])
        combined = labels.combine("supervisor", [hr, research])
        assert combined == labels.Labels("supervisor", ("grp-hr-admins",), "restricted")

    def test_nothing_combined_is_general(self) -> None:
        assert labels.combine("supervisor", []).sensitivity == "general"


# --- Store --------------------------------------------------------------------


class TestStore:
    def test_users_only_see_their_own(self) -> None:
        now = time.time()
        _record(ALICE, "conv-a", "t1", when=now)
        _record(BOB, "conv-b", "t2", when=now)

        alice = asyncio.run(store.list_conversations(ALICE, now=now))
        assert [c.conversation_id for c in alice] == ["conv-a"]
        assert asyncio.run(store.get_conversation(BOB, "conv-a", now=now)) is None
        assert asyncio.run(store.delete_conversation(BOB, "conv-a")) is False
        assert asyncio.run(store.get_conversation(ALICE, "conv-a", now=now)) is not None

    def test_same_conversation_id_from_two_users_stays_separate(self) -> None:
        """A client reusing someone else's conversation ID only writes its own partition."""
        now = time.time()
        _record(ALICE, "conv-x", "t1", when=now, prompt="Alice's question")
        _record(BOB, "conv-x", "t2", when=now, prompt="Bob's question")

        _, alice_turns = asyncio.run(store.get_conversation(ALICE, "conv-x", now=now))
        assert [t["prompt"] for t in alice_turns] == ["Alice's question"]

    def test_turns_title_and_count(self) -> None:
        now = time.time()
        _record(ALICE, "conv-a", "t1", when=now - 60, prompt="First")
        _record(ALICE, "conv-a", "t2", when=now, prompt="Second " + "x" * 80)

        conv, turns = asyncio.run(store.get_conversation(ALICE, "conv-a", now=now))
        assert conv.turn_count == 2
        assert conv.title.startswith("Second") and conv.title.endswith("…")
        assert [t["turnId"] for t in turns] == ["t1", "t2"]

    def test_windows(self) -> None:
        now = time.time()
        _record(ALICE, "c-new", "t1", when=now - 1 * DAY)
        _record(ALICE, "c-old", "t2", when=now - 45 * DAY)
        _record(ALICE, "c-expired", "t3", when=now - 100 * DAY)

        recent = asyncio.run(store.list_conversations(ALICE, store.RECENT, now=now))
        older = asyncio.run(store.list_conversations(ALICE, store.OLDER, now=now))
        assert [c.conversation_id for c in recent] == ["c-new"]
        assert [c.conversation_id for c in older] == ["c-old"]
        assert asyncio.run(store.get_conversation(ALICE, "c-expired", now=now)) is None

    def test_newest_first(self) -> None:
        now = time.time()
        _record(ALICE, "c1", "t1", when=now - 3 * DAY)
        _record(ALICE, "c2", "t2", when=now - 1 * DAY)
        convs = asyncio.run(store.list_conversations(ALICE, now=now))
        assert [c.conversation_id for c in convs] == ["c2", "c1"]

    def test_delete_removes_turns_and_replies(self) -> None:
        now = time.time()
        asyncio.run(
            store.record_turn(
                oid=ALICE,
                conversation_id="conv-a",
                turn_id="t1",
                accepted_at=now,
                prompt="Q",
                answer="A",
                answer_labels=labels.Labels("supervisor"),
                replies=[store.AgentReply("hr", "Q", "R", labels.label_reply("hr", []))],
            )
        )
        assert len(store._memory) == 3  # conversation, turn, reply

        assert asyncio.run(store.delete_conversation(ALICE, "conv-a")) is True
        assert store._memory == {}

    def test_clear_recent_keeps_older_and_forget_all_removes_everything(self) -> None:
        now = time.time()
        _record(ALICE, "c-new", "t1", when=now - 1 * DAY)
        _record(ALICE, "c-old", "t2", when=now - 45 * DAY)
        _record(BOB, "c-bob", "t3", when=now)

        assert asyncio.run(store.delete_conversations(ALICE, store.RECENT, now=now)) == 1
        older = asyncio.run(store.list_conversations(ALICE, store.OLDER, now=now))
        assert [c.conversation_id for c in older] == ["c-old"]

        assert asyncio.run(store.delete_conversations(ALICE, store.ALL, now=now)) == 1
        assert asyncio.run(store.list_conversations(ALICE, store.OLDER, now=now)) == []
        # Bob's history is untouched.
        assert len(asyncio.run(store.list_conversations(BOB, now=now))) == 1

    def test_purge_deletes_every_users_expired_history(self) -> None:
        now = time.time()
        _record(ALICE, "c-expired", "t1", when=now - 91 * DAY)
        _record(BOB, "c-expired", "t2", when=now - 120 * DAY)
        _record(BOB, "c-kept", "t3", when=now - 89 * DAY)

        assert asyncio.run(store.purge_expired(now=now)) == 2
        keys = {(pk, rk.split("|")[1]) for pk, rk in store._memory}
        assert keys == {(BOB, "c-kept")}

    def test_invalid_ids_are_refused(self) -> None:
        with pytest.raises(store.ConversationStoreError):
            _record(ALICE, "bad|id", "t1", when=time.time())
        with pytest.raises(store.ConversationStoreError):
            asyncio.run(store.list_conversations("not a valid oid!"))
        assert asyncio.run(store.get_conversation(ALICE, "../etc")) is None

    def test_long_text_is_capped(self) -> None:
        now = time.time()
        asyncio.run(
            store.record_turn(
                oid=ALICE,
                conversation_id="c1",
                turn_id="t1",
                accepted_at=now,
                prompt="Q",
                answer="x" * (store.MAX_TEXT_CHARS + 500),
                answer_labels=labels.Labels("supervisor"),
                replies=[],
            )
        )
        _, turns = asyncio.run(store.get_conversation(ALICE, "c1", now=now))
        assert len(turns[0]["answer"]) == store.MAX_TEXT_CHARS


# --- Routes, end to end with the inbox worker ----------------------------------


class _RouteHarness:
    """The supervisor app with a fake caller and moderation (shared by the route tests)."""

    @pytest.fixture(autouse=True)
    def _deps(self) -> Any:
        from stss_shared.auth import CallerContext, validate_token
        from stss_shared.rate_limiter import check_rate_limit

        self.caller = ALICE

        async def _caller() -> CallerContext:
            return CallerContext(
                subject=self.caller,
                name="User",
                oid=self.caller,
                groups=["HR"],
                raw_token=user_token(self.caller, ["HR"]),
            )

        async def _no_limit() -> None:
            return None

        self._overrides = {validate_token: _caller, check_rate_limit: _no_limit}
        with (
            patch("stss_shared.agent_app.moderate_text", new_callable=AsyncMock) as mod_in,
            patch("stss_shared.task_intake.moderate_text", new_callable=AsyncMock) as mod_out,
        ):
            mod_in.return_value = SAFE
            mod_out.return_value = SAFE
            self.moderate_output = mod_out
            yield

    def _client(self) -> TestClient:
        app = create_agent_app(CARD, accept_tasks=True)
        app.dependency_overrides.update(self._overrides)
        return TestClient(app)

    @staticmethod
    def _ask(client: TestClient, inbox: Any, prompt: str, conv: str, handler: Any) -> None:
        resp = client.post(
            "/a2a/tasks",
            json={"message": {"role": "user", "content": prompt}},
            headers={"X-Conversation-Id": conv},
        )
        assert resp.status_code == 202
        asyncio.run(inbox.drain(handler, agent="test-agent"))

    @staticmethod
    async def _hr_and_research(task: Any) -> dict:
        prompt = task.payload["prompt"]
        return {
            "content": f"Combined: {prompt}",
            "agent_replies": [
                {
                    "agent": "hr",
                    "question": prompt,
                    "content": "HR says",
                    "document_groups": ["grp-hr-admins"],
                },
                {
                    "agent": "research",
                    "question": prompt,
                    "content": "Web says",
                    "document_groups": [],
                },
            ],
        }


class TestRoutes(_RouteHarness):
    def test_completed_turn_is_listed_and_readable(self, inbox: Any) -> None:
        with self._client() as client:
            self._ask(client, inbox, "What is PTO?", "conv-1", self._hr_and_research)
            listed = client.get("/conversations").json()["conversations"]
            conv = client.get("/conversations/conv-1").json()

        assert [c["id"] for c in listed] == ["conv-1"]
        assert listed[0]["title"] == "What is PTO?"
        assert [t["prompt"] for t in conv["turns"]] == ["What is PTO?"]
        assert conv["turns"][0]["answer"] == "Combined: What is PTO?"

    def test_replies_are_stored_separately_with_labels(self, inbox: Any) -> None:
        with self._client() as client:
            self._ask(client, inbox, "Bands?", "conv-1", self._hr_and_research)

        rows = {
            rk.split("|")[0] + "|" + rk.split("|")[-1]: e for (_, rk), e in store._memory.items()
        }
        assert rows["r|hr"]["sensitivity"] == "restricted"
        assert rows["r|hr"]["document_groups"] == '["grp-hr-admins"]'
        assert rows["r|research"]["sensitivity"] == "general"
        # The combined answer is never cleaner than its sources.
        turn = next(e for (_, rk), e in store._memory.items() if rk.startswith("t|"))
        assert turn["sensitivity"] == "restricted"
        # The API never returns the per-agent rows or labels.

    def test_other_users_see_nothing(self, inbox: Any) -> None:
        with self._client() as client:
            self._ask(client, inbox, "Alice's secret", "conv-1", self._hr_and_research)
            self.caller = BOB
            listed = client.get("/conversations").json()["conversations"]
            read = client.get("/conversations/conv-1")
            deleted = client.delete("/conversations/conv-1")
            cleared = client.delete("/conversations?scope=all").json()
            self.caller = ALICE
            still_there = client.get("/conversations/conv-1")

        assert listed == []
        assert read.status_code == 404
        assert deleted.status_code == 404
        assert cleared == {"deleted": 0}
        assert still_there.status_code == 200

    def test_delete_one_and_clear(self, inbox: Any) -> None:
        with self._client() as client:
            self._ask(client, inbox, "One", "conv-1", self._hr_and_research)
            self._ask(client, inbox, "Two", "conv-2", self._hr_and_research)
            deleted = client.delete("/conversations/conv-1")
            after_one = [c["id"] for c in client.get("/conversations").json()["conversations"]]
            cleared = client.delete("/conversations?scope=recent").json()
            after_all = client.get("/conversations").json()["conversations"]

        assert deleted.status_code == 204
        assert after_one == ["conv-2"]
        assert cleared == {"deleted": 1}
        assert after_all == []

    def test_scope_and_window_are_validated(self) -> None:
        with self._client() as client:
            assert client.delete("/conversations").status_code == 422
            assert client.delete("/conversations?scope=everything").status_code == 422
            assert client.get("/conversations?window=ancient").status_code == 422

    def test_failed_turn_is_not_saved(self, inbox: Any) -> None:
        async def failing(task: Any) -> dict:  # noqa: ARG001
            return {"error": "boom"}

        with self._client() as client:
            self._ask(client, inbox, "Q", "conv-1", failing)
            listed = client.get("/conversations").json()["conversations"]

        assert listed == []

    def test_unmoderated_reply_is_not_kept(self, inbox: Any) -> None:
        """Each stored reply passes Content Safety on its own."""
        self.moderate_output.side_effect = [SAFE, UNSAFE, SAFE]  # answer, hr, research

        with self._client() as client:
            self._ask(client, inbox, "Q", "conv-1", self._hr_and_research)

        agents = sorted(rk.split("|")[-1] for (_, rk) in store._memory if rk.startswith("r|"))
        assert agents == ["research"]

    def test_history_failure_does_not_fail_the_answer(self, inbox: Any) -> None:
        with (
            patch(
                "stss_shared.task_intake.conversation_store.record_turn",
                new_callable=AsyncMock,
                side_effect=store.ConversationStoreError("down"),
            ),
            self._client() as client,
        ):
            resp = client.post(
                "/a2a/tasks",
                json={"message": {"content": "Q"}},
                headers={"X-Conversation-Id": "conv-1"},
            )
            asyncio.run(inbox.drain(self._hr_and_research, agent="test-agent"))
            done = client.get(f"/a2a/tasks/{resp.json()['task_id']}").json()

        assert done["status"] == "completed"
        assert done["content"] == "Combined: Q"

    def test_store_unavailable_is_503(self) -> None:
        with (
            patch(
                "stss_shared.agent_app.conversation_store.list_conversations",
                new_callable=AsyncMock,
                side_effect=store.ConversationStoreError("down"),
            ),
            self._client() as client,
        ):
            resp = client.get("/conversations")

        assert resp.status_code == 503
