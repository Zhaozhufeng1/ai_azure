"""Short-term context and leak prevention (plan phase 2, layers L2-L4 and L6 tests).

docs/plans/conversation-history-and-memory.md, sections 3 and 5:
- the rule (labels.may_receive) for every destination
- per-destination context (context.assemble): the "Falcon" cases, mixed
  turns, cross-group, revoked access, budgets, the short-term window
- rewrites and taint (context.rewrite, the supervisor's per-target questions)
- per-(conversation, agent) summaries and their deletion
- labels stored by the inbox worker (question taint, prompt labels)
- the outbound check on web_search (L4)
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from stss_shared import context, labels
from stss_shared import conversation_store as store
from stss_shared.content_safety import ModerationResult, ModerationSeverity
from stss_shared.labels import Labels

DAY = 86_400
ALICE = "11111111-1111-1111-1111-111111111111"
BOB = "22222222-2222-2222-2222-222222222222"
HR_ADMINS = "grp-hr-admins"
MANAGERS = "grp-managers"
ALICE_GROUPS = [HR_ADMINS, MANAGERS, "grp-hr-users"]
FALCON = "Project Falcon raises analyst salaries to $98,000 in March."
SAFE = ModerationResult(approved=True, severity=ModerationSeverity.SAFE, reason="", categories=[])
UNSAFE = ModerationResult(
    approved=False, severity=ModerationSeverity.HIGH, reason="blocked", categories=["Hate"]
)


@pytest.fixture(autouse=True)
def _env(clean_env: None) -> Any:  # noqa: ARG001
    # Short-term memory is off by default (0); these tests turn it on.
    os.environ["CONTEXT_SHORT_MEMORY_TOKENS"] = "1000"
    os.environ["DOCUMENT_GROUP_SENSITIVITY"] = (
        f'{{"{HR_ADMINS}": "restricted", "{MANAGERS}": "confidential"}}'
    )
    os.environ["AGENT_LABEL_POLICY"] = (
        '{"hr": {"default": "confidential", "max": "restricted", "group": "hr",'
        ' "accepts": ["hr"], "egress": "internal"},'
        ' "research": {"default": "general", "max": "general", "group": "research",'
        ' "accepts": ["research"], "egress": "external"},'
        ' "finance": {"default": "confidential", "max": "restricted", "group": "finance",'
        ' "accepts": ["finance"], "egress": "internal"}}'
    )
    from stss_shared.config import get_settings

    get_settings.cache_clear()
    labels.reset_cache()
    yield
    get_settings.cache_clear()
    labels.reset_cache()


def _reply(agent: str, content: str, groups: list[str] | None, question: str = "") -> Any:
    return store.AgentReply(
        agent=agent,
        question=question or f"question to {agent}",
        content=content,
        labels=labels.label_reply(agent, groups),
    )


def _turn(
    conv: str,
    turn: str,
    prompt: str,
    replies: list[Any],
    *,
    when: float,
    oid: str = ALICE,
    prompt_labels: Labels | None = None,
) -> None:
    answer_labels = labels.combine("supervisor", [r.labels for r in replies])
    asyncio.run(
        store.record_turn(
            oid=oid,
            conversation_id=conv,
            turn_id=turn,
            accepted_at=when,
            prompt=prompt,
            answer="combined: " + " / ".join(r.content for r in replies),
            answer_labels=answer_labels,
            replies=replies,
            prompt_labels=prompt_labels
            if prompt_labels is not None
            else labels.combine(labels.USER, [answer_labels]),
            now=when,
        )
    )


def _summaries(oid: str, conv: str, agents: list[str], now: float) -> None:
    asyncio.run(context.update_summaries(oid, conv, agents, llm=MagicMock(), now=now))


def _ctx(dest: str, conv: str, groups: list[str] = ALICE_GROUPS, oid: str = ALICE) -> Any:
    loaded = asyncio.run(context.load(oid, conv))
    return context.assemble(dest, loaded, groups)


# --- The rule ------------------------------------------------------------------


class TestRule:
    def _piece(self, agent: str, groups: list[str] | None) -> Labels:
        return labels.label_reply(agent, groups)

    def test_own_group_and_sensitivity(self) -> None:
        hr = labels.destination("hr")
        assert labels.may_receive(self._piece("hr", [HR_ADMINS]), hr, ALICE_GROUPS)

    def test_other_group_needs_general(self) -> None:
        finance = labels.destination("finance")
        assert not labels.may_receive(self._piece("hr", []), finance, ALICE_GROUPS)
        assert labels.may_receive(self._piece("research", []), finance, ALICE_GROUPS)

    def test_external_receives_general_only(self) -> None:
        research = labels.destination("research")
        assert research.external
        assert not labels.may_receive(self._piece("hr", [HR_ADMINS]), research, ALICE_GROUPS)
        assert not labels.may_receive(self._piece("hr", []), research, ALICE_GROUPS)
        assert labels.may_receive(self._piece("research", []), research, ALICE_GROUPS)

    def test_aggregation_receives_everything_the_user_can_see(self) -> None:
        agg = labels.destination(labels.AGGREGATION)
        assert labels.may_receive(self._piece("hr", [HR_ADMINS]), agg, ALICE_GROUPS)
        assert labels.may_receive(self._piece("finance", []), agg, ALICE_GROUPS)

    def test_current_groups_are_checked(self) -> None:
        agg = labels.destination(labels.AGGREGATION)
        piece = self._piece("hr", [HR_ADMINS])
        assert not labels.may_receive(piece, agg, ["grp-hr-users"])

    def test_unreported_documents_fail_closed(self) -> None:
        piece = self._piece("hr", None)
        assert piece.sensitivity == "restricted"
        assert not labels.may_receive(piece, labels.destination("research"), ALICE_GROUPS)

    def test_unknown_agent_fails_closed(self) -> None:
        dest = labels.destination("new-agent")
        assert dest.external and dest.accepts == ("new-agent",)
        assert not labels.may_receive(self._piece("hr", []), dest, ALICE_GROUPS)
        assert labels.may_receive(self._piece("research", []), dest, ALICE_GROUPS)

    def test_unknown_sensitivity_is_never_sent(self) -> None:
        piece = Labels("research", (), "top-secret")
        assert not labels.may_send(piece, labels.destination(labels.AGGREGATION))


# --- Context per destination ----------------------------------------------------


class TestContext:
    def test_falcon_in_current_conversation_never_reaches_research(self) -> None:
        now = time.time()
        _turn("c1", "t1", "Falcon salary plan?", [_reply("hr", FALCON, [HR_ADMINS])], when=now)

        research = _ctx("research", "c1")
        hr = _ctx("hr", "c1")
        agg = _ctx(labels.AGGREGATION, "c1")

        assert "Falcon" not in research.text and "98,000" not in research.text
        assert FALCON in hr.text
        assert FALCON in agg.text
        assert agg.labels.sensitivity == "restricted"
        assert research.labels.sensitivity == "general"

    def test_falcon_in_another_conversation_never_reaches_research(self) -> None:
        now = time.time()
        _turn(
            "c1", "t1", "Falcon salary plan?", [_reply("hr", FALCON, [HR_ADMINS])], when=now - DAY
        )
        _summaries(ALICE, "c1", ["hr"], now - DAY)

        research = _ctx("research", "c2")
        hr = _ctx("hr", "c2")

        assert research.empty
        assert "Falcon" in hr.text and "other recent conversations" in hr.text

    def test_mixed_turn_research_sees_only_its_own_reply(self) -> None:
        now = time.time()
        _turn(
            "c1",
            "t1",
            "Bands vs market?",
            [_reply("hr", FALCON, [HR_ADMINS]), _reply("research", "Market median is high.", [])],
            when=now,
        )

        research = _ctx("research", "c1")

        assert "Market median is high." in research.text
        assert "Falcon" not in research.text
        # Neither the combined answer nor the prompt of a non-general turn.
        assert "combined:" not in research.text
        assert "Bands vs market?" not in research.text
        # Its own question is kept with its reply.
        assert "question to research" in research.text

    def test_general_prompts_are_shared(self) -> None:
        now = time.time()
        _turn("c1", "t1", "What is the PTO policy?", [_reply("research", "20 days.", [])], when=now)

        assert "User: What is the PTO policy?" in _ctx("research", "c1").text

    def test_cross_group_internal_agent(self) -> None:
        now = time.time()
        _turn("c1", "t1", "Q", [_reply("hr", "Manager guidance.", [])], when=now)

        finance = _ctx("finance", "c1")

        assert "Manager guidance." not in finance.text

    def test_revoked_access_removes_hr_pieces_everywhere(self) -> None:
        now = time.time()
        _turn("c1", "t1", "Falcon?", [_reply("hr", FALCON, [HR_ADMINS])], when=now)
        _summaries(ALICE, "c1", ["hr"], now)
        left = ["grp-hr-users"]  # Alice left hr-admins

        for dest in ("hr", "research", labels.AGGREGATION):
            assert "Falcon" not in _ctx(dest, "c1", groups=left).text
            assert "Falcon" not in _ctx(dest, "c2", groups=left).text

    def test_only_the_callers_own_history(self) -> None:
        now = time.time()
        _turn("c1", "t1", "Alice's question", [_reply("research", "For Alice.", [])], when=now)
        _summaries(ALICE, "c1", ["research"], now)

        assert _ctx(labels.AGGREGATION, "c1", oid=BOB).empty
        assert _ctx(labels.AGGREGATION, "c2", oid=BOB).empty

    def test_short_term_window(self) -> None:
        now = time.time()
        _turn("old", "t1", "Old", [_reply("research", "Old answer.", [])], when=now - 11 * DAY)
        _summaries(ALICE, "old", ["research"], now - 11 * DAY)

        assert _ctx(labels.AGGREGATION, "old").empty  # long-term now (phase 3)
        assert _ctx(labels.AGGREGATION, "new").empty

    def test_keeps_the_last_ten_turns_by_default(self) -> None:
        now = time.time()
        for i in range(12):
            _turn("c1", f"t{i}", f"Q{i:02}", [_reply("research", f"A{i:02}", [])], when=now + i)

        text = _ctx(labels.AGGREGATION, "c1").text

        assert "Q01" not in text and "A01" not in text
        assert all(f"Q{i:02}" in text and f"A{i:02}" in text for i in range(2, 12))
        assert text.index("Q02") < text.index("Q11")  # oldest first, as read
        assert text.index("User: Q11") < text.index("A11")

    def test_turn_count_setting(self) -> None:
        os.environ["CONTEXT_CURRENT_TURNS"] = "2"
        from stss_shared.config import get_settings

        get_settings.cache_clear()
        now = time.time()
        for i in range(5):
            _turn("c1", f"t{i}", f"Q{i}", [_reply("research", f"A{i}", [])], when=now + i)

        text = _ctx(labels.AGGREGATION, "c1").text

        assert "Q2" not in text and "Q3" in text and "A4" in text

    def test_a_long_turn_is_kept_whole(self) -> None:
        """No size cut-off: a very long latest reply does not push the turns out."""
        now = time.time()
        _turn("c1", "t0", "Q0", [_reply("research", "A0", [])], when=now)
        _turn("c1", "t1", "Q1", [_reply("research", "A1 " + "x" * 20_000, [])], when=now + 1)

        text = _ctx(labels.AGGREGATION, "c1").text

        assert "User: Q0" in text and "A0" in text and "x" * 20_000 in text

    def test_zero_turns_means_no_current_conversation(self) -> None:
        os.environ["CONTEXT_CURRENT_TURNS"] = "0"
        from stss_shared.config import get_settings

        get_settings.cache_clear()
        _turn("c1", "t0", "Q0", [_reply("research", "A0", [])], when=time.time())

        assert _ctx(labels.AGGREGATION, "c1").empty

    def test_store_failure_answers_without_context(self) -> None:
        with patch.object(
            store, "conversation_pieces", AsyncMock(side_effect=store.ConversationStoreError("x"))
        ):
            loaded = asyncio.run(context.load(ALICE, "c1"))
        assert loaded.current == [] and loaded.others == []


# --- Rewrites and taint ---------------------------------------------------------


class TestRewrite:
    def test_no_context_no_llm_call(self) -> None:
        llm = MagicMock()
        llm.chat = AsyncMock()
        q, lab = asyncio.run(
            context.rewrite("Hi", context.Context("hr"), labels.destination("hr"), llm)
        )
        assert (q, lab.sensitivity) == ("Hi", "general")
        llm.chat.assert_not_called()

    def test_rewrite_carries_the_taint_of_its_context(self) -> None:
        _turn("c1", "t1", "Falcon?", [_reply("hr", FALCON, [HR_ADMINS])], when=time.time())
        ctx = _ctx("hr", "c1")
        llm = MagicMock()
        llm.chat = AsyncMock(return_value="What is the Falcon plan for part-timers?")

        q, lab = asyncio.run(
            context.rewrite("and part-timers?", ctx, labels.destination("hr"), llm)
        )

        assert q == "What is the Falcon plan for part-timers?"
        assert lab.sensitivity == "restricted" and lab.document_groups == (HR_ADMINS,)

    def test_tainted_context_is_refused_for_external(self) -> None:
        tainted = context.Context(
            "research", text="Falcon", labels=Labels(labels.USER, (), "confidential")
        )
        llm = MagicMock()
        llm.chat = AsyncMock(return_value="Falcon salaries")

        q, lab = asyncio.run(
            context.rewrite("and trends?", tainted, labels.destination("research"), llm)
        )

        assert q == "and trends?" and lab.sensitivity == "general"
        llm.chat.assert_not_called()

    def test_external_rewrite_is_generic(self) -> None:
        _turn("c1", "t1", "PTO?", [_reply("research", "20 days.", [])], when=time.time())
        llm = MagicMock()
        llm.chat = AsyncMock(return_value="PTO for part-time employees")

        asyncio.run(
            context.rewrite(
                "and part-timers?", _ctx("research", "c1"), labels.destination("research"), llm
            )
        )

        system = llm.chat.call_args[0][0][0]["content"]
        assert "public web search engine" in system

    def test_failed_rewrite_uses_the_message(self) -> None:
        _turn("c1", "t1", "PTO?", [_reply("research", "20 days.", [])], when=time.time())
        llm = MagicMock()
        llm.chat = AsyncMock(side_effect=RuntimeError("down"))

        q, lab = asyncio.run(
            context.rewrite("and?", _ctx("research", "c1"), labels.destination("research"), llm)
        )

        assert (q, lab.sensitivity) == ("and?", "general")


class TestSupervisorQuestions:
    """End to end in the supervisor: each specialist gets its own question."""

    def _run(self, prompt: str, conv: str, chat: list[str], targets_reply: dict) -> Any:
        from agents.supervisor import app as sup

        llm = MagicMock()
        llm.chat = AsyncMock(side_effect=chat)
        orchestrator = MagicMock()
        orchestrator.fan_out = AsyncMock(return_value=targets_reply)
        with (
            patch.object(sup, "AoaiClient", return_value=llm),
            patch.object(sup, "WorkflowOrchestrator", return_value=orchestrator),
        ):
            result = asyncio.run(
                sup.answer_with_context(
                    prompt,
                    caller_oid=ALICE,
                    caller_groups=ALICE_GROUPS,
                    mcp_token="t",
                    conversation_id=conv,
                )
            )
        return result, llm, orchestrator

    def test_falcon_does_not_reach_research(self) -> None:
        now = time.time()
        _turn("c1", "t1", "Falcon salary plan?", [_reply("hr", FALCON, [HR_ADMINS])], when=now - 60)
        _turn("c1", "t2", "Market trends?", [_reply("research", "Rising.", [])], when=now - 30)

        (content, replies, used), llm, orchestrator = self._run(
            "and for analysts?",
            "c1",
            [
                "Falcon plan vs market for analysts?",  # aggregation rewrite
                "research",  # router
                "Market salary trends for analysts",  # research rewrite
                "Final.",  # aggregation
            ],
            {"results": {"research": "Up 3%."}, "errors": {}, "document_groups": {"research": []}},
        )

        research_rewrite = llm.chat.call_args_list[2][0][0]
        assert "Falcon" not in str(research_rewrite) and "98,000" not in str(research_rewrite)
        assert orchestrator.fan_out.call_args[1]["prompts"] == {
            "research": "Market salary trends for analysts"
        }
        # The router saw the aggregation's rewrite; the aggregation saw everything.
        assert "Falcon plan vs market" in str(llm.chat.call_args_list[1][0][0])
        assert FALCON in str(llm.chat.call_args_list[3][0][0])
        assert replies[0]["question_labels"]["sensitivity"] == "general"
        assert used.sensitivity == "restricted"
        assert content == "Final."

    def test_each_question_is_logged_without_its_text(self, caplog: Any) -> None:
        import logging

        with caplog.at_level(logging.INFO, logger="agents.supervisor.app"):
            self._run(
                "What is PTO?",
                "none-yet",
                ["research", "Final."],
                {"results": {"research": "20."}, "errors": {}, "document_groups": {"research": []}},
            )

        lines = [
            r.getMessage() for r in caplog.records if r.getMessage().startswith("Question for")
        ]
        assert lines == ["Question for research: as is (context pieces: 0)"]

    def test_same_context_reuses_the_aggregation_rewrite(self) -> None:
        # Only general pieces: hr and the aggregation receive the same context.
        _turn("c1", "t1", "PTO?", [_reply("research", "20 days.", [])], when=time.time() - 30)
        hr_only = ["grp-hr-users"]
        from agents.supervisor import app as sup

        llm = MagicMock()
        llm.chat = AsyncMock(side_effect=["PTO for part-timers?", "hr", "Final."])
        orchestrator = MagicMock()
        orchestrator.fan_out = AsyncMock(
            return_value={
                "results": {"hr": "10 days."},
                "errors": {},
                "document_groups": {"hr": []},
            }
        )
        with (
            patch.object(sup, "AoaiClient", return_value=llm),
            patch.object(sup, "WorkflowOrchestrator", return_value=orchestrator),
        ):
            asyncio.run(
                sup.answer_with_context(
                    "and part-timers?",
                    caller_oid=ALICE,
                    caller_groups=hr_only,
                    mcp_token="t",
                    conversation_id="c1",
                )
            )

        assert llm.chat.await_count == 3  # no separate rewrite for hr
        assert orchestrator.fan_out.call_args[1]["prompts"] == {"hr": "PTO for part-timers?"}

    def test_withheld_rewrite_is_logged(self) -> None:
        from agents.supervisor import app as sup

        tainted = (Labels(labels.USER, (), "restricted"),)
        with (
            patch.object(sup.context, "rewrite", AsyncMock(return_value=("Falcon", tainted[0]))),
            patch.object(sup, "security_event") as event,
        ):
            loaded = context.Loaded(
                current=[
                    store.Piece("reply", "c", "t", 1.0, "x", Labels("research", (), "general"))
                ]
            )
            agg = context.Context(labels.AGGREGATION, text="other", keys=frozenset({"k"}))
            questions = asyncio.run(
                sup._questions(
                    "and?", ["research"], loaded, [], agg, ("q", Labels("user")), MagicMock()
                )
            )

        assert questions["research"][0] == "and?"
        assert event.call_args[0][0] == "context_withheld"


# --- Summaries -------------------------------------------------------------------


class TestSummaries:
    def test_one_summary_per_agent_with_its_labels(self) -> None:
        now = time.time()
        _turn(
            "c1",
            "t1",
            "Q",
            [_reply("hr", FALCON, [HR_ADMINS]), _reply("research", "Rising.", [])],
            when=now,
        )
        _summaries(ALICE, "c1", ["hr", "research"], now)

        found = asyncio.run(store.recent_summaries(ALICE, since=now - DAY))
        by_agent = {p.labels.source_agent: p for p in found}

        assert set(by_agent) == {"hr", "research"}
        assert "Falcon" in by_agent["hr"].text and "Falcon" not in by_agent["research"].text
        assert by_agent["hr"].labels.sensitivity == "restricted"
        assert by_agent["research"].labels.sensitivity == "general"

    def test_long_replies_are_summarized_and_moderated(self) -> None:
        now = time.time()
        _turn("c1", "t1", "Q", [_reply("research", "y" * 2000, [])], when=now)
        llm = MagicMock()
        llm.chat = AsyncMock(return_value="Short summary.")

        with patch.object(context, "moderate_text", AsyncMock(return_value=SAFE)) as mod:
            asyncio.run(context.update_summaries(ALICE, "c1", ["research"], llm=llm, now=now))

        found = asyncio.run(store.recent_summaries(ALICE, since=now - DAY))
        assert found[0].text == "Short summary."
        mod.assert_awaited_once()

    def test_unsafe_summary_is_not_kept(self) -> None:
        now = time.time()
        _turn("c1", "t1", "Q", [_reply("research", "y" * 2000, [])], when=now)
        llm = MagicMock()
        llm.chat = AsyncMock(return_value="Bad.")

        with patch.object(context, "moderate_text", AsyncMock(return_value=UNSAFE)):
            asyncio.run(context.update_summaries(ALICE, "c1", ["research"], llm=llm, now=now))

        assert asyncio.run(store.recent_summaries(ALICE, since=now - DAY)) == []

    def test_deleting_a_conversation_deletes_its_summaries(self) -> None:
        now = time.time()
        _turn("c1", "t1", "Q", [_reply("research", "A.", [])], when=now)
        _summaries(ALICE, "c1", ["research"], now)

        assert asyncio.run(store.delete_conversation(ALICE, "c1"))
        assert asyncio.run(store.recent_summaries(ALICE, since=0)) == []
        assert store._memory == {}

    def test_off_no_summary_written_or_read(self) -> None:
        """CONTEXT_SHORT_MEMORY_TOKENS=0 (the default): short-term memory is off."""
        now = time.time()
        _turn("c1", "t1", "Q", [_reply("research", "Earlier answer.", [])], when=now)
        _summaries(ALICE, "c1", ["research"], now)  # written while on
        os.environ["CONTEXT_SHORT_MEMORY_TOKENS"] = "0"
        from stss_shared.config import get_settings

        get_settings.cache_clear()
        _turn("c2", "t2", "Q", [_reply("research", "Other answer.", [])], when=now)
        llm = MagicMock()
        llm.chat = AsyncMock(return_value="Summary.")
        asyncio.run(context.update_summaries(ALICE, "c2", ["research"], llm=llm, now=now))

        llm.chat.assert_not_called()
        found = asyncio.run(store.recent_summaries(ALICE, since=now - DAY))
        assert [p.conversation_id for p in found] == ["c1"]  # c2 not written
        loaded = asyncio.run(context.load(ALICE, "c3"))
        assert loaded.others == []  # c1 not read
        assert _ctx(labels.AGGREGATION, "c3").empty

    def test_off_keeps_the_current_conversation(self) -> None:
        os.environ["CONTEXT_SHORT_MEMORY_TOKENS"] = "0"
        from stss_shared.config import get_settings

        get_settings.cache_clear()
        _turn("c1", "t1", "Q1", [_reply("research", "A1", [])], when=time.time())

        text = _ctx(labels.AGGREGATION, "c1").text
        assert "User: Q1" in text and "A1" in text


# --- Labels stored by the inbox worker ---------------------------------------------


class TestRecordedLabels:
    def test_question_taint_and_prompt_labels(self) -> None:
        from stss_shared import task_intake
        from stss_shared.message_bus import TaskMessage

        task = TaskMessage(
            task_id="t",
            session_id="s",
            source="apim",
            target="supervisor",
            message_type="request",
            payload={"prompt": "and part-timers?"},
            caller_oid=ALICE,
        )
        payload = {
            "content": "Final.",
            "agent_replies": [
                {
                    "agent": "hr",
                    "question": "Falcon for part-timers?",
                    "question_labels": {
                        "document_groups": [HR_ADMINS],
                        "sensitivity": "restricted",
                    },
                    "content": "Part-timers too.",
                    "document_groups": [],
                }
            ],
            "context_labels": {"document_groups": [HR_ADMINS], "sensitivity": "restricted"},
        }
        asyncio.run(
            task_intake._record_history(
                task, payload, conversation_id="c1", turn_id="t1", accepted_at=time.time()
            )
        )

        pieces = asyncio.run(store.conversation_pieces(ALICE, "c1"))
        reply = next(p for p in pieces if p.kind == "reply")
        prompt = next(p for p in pieces if p.kind == "prompt")
        assert reply.labels == Labels("hr", (HR_ADMINS,), "restricted")
        assert prompt.labels == Labels(labels.USER, (HR_ADMINS,), "restricted")

    def test_garbled_labels_are_restricted(self) -> None:
        from stss_shared import task_intake

        assert task_intake._labels_from("oops", "hr").sensitivity == "restricted"
        assert task_intake._labels_from(None, "hr").sensitivity == "general"


# --- Outbound check (L4) -------------------------------------------------------------


class TestOutboundCheck:
    @pytest.fixture(autouse=True)
    def _terms(self) -> Any:
        from mcp_server.tools import outbound_check

        self.oc = outbound_check
        with patch.object(
            outbound_check, "_fetch_terms", AsyncMock(return_value=["Falcon", "Blue Heron"])
        ) as fetch:
            self.fetch = fetch
            yield

    def _check(self, query: str) -> Any:
        return asyncio.run(self.oc.check(query))

    @pytest.mark.parametrize(
        ("query", "rule"),
        [
            ("Project Falcon salary benchmark", "term"),
            ("blue heron launch date", "term"),
            ("analyst salary $98,000 competitive?", "money"),
            ("is 120000 EUR a good salary", "money"),
            ("95k USD for an analyst", "money"),
            ("contact jane.doe@contoso.com", "email"),
            ("call +44 20 7946 0958", "phone"),
            ("SSN 123-45-6789 format", "ssn"),
        ],
    )
    def test_blocks(self, query: str, rule: str) -> None:
        assert self._check(query).rule == rule

    @pytest.mark.parametrize(
        "query",
        [
            "market salary trends for finance analysts 2024-2025",
            "average PTO days in Europe",
            "falconry clubs near London",  # a term matches whole words only
            "iPhone price $999",
        ],
    )
    def test_allows(self, query: str) -> None:
        assert self._check(query).allowed

    def test_unreadable_list_blocks_when_nothing_is_cached(self) -> None:
        self.fetch.side_effect = self.oc.OutboundCheckUnavailable("down")
        assert self._check("average PTO").rule == "unavailable"

    def test_unreadable_list_uses_the_cached_one(self) -> None:
        assert self._check("average PTO").allowed
        self.oc._terms = (time.monotonic() - 10_000, ["Falcon"])  # expired
        self.fetch.side_effect = self.oc.OutboundCheckUnavailable("down")
        assert self._check("Falcon").rule == "term"
        assert self._check("average PTO").allowed


class TestOutboundFetch:
    def _settings(self, secret: str) -> None:
        os.environ["KEY_VAULT_URL"] = "https://kv.example"
        os.environ["OUTBOUND_TERMS_SECRET"] = secret
        from stss_shared.config import get_settings

        get_settings.cache_clear()

    def _fetch(self, response: Any) -> Any:
        from mcp_server.tools import outbound_check

        client = MagicMock()
        client.get = AsyncMock(return_value=response)
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        with (
            patch.object(outbound_check.httpx, "AsyncClient", return_value=client),
            patch.object(outbound_check.key_vault, "_headers", AsyncMock(return_value={})),
        ):
            return asyncio.run(outbound_check._fetch_terms()), client

    def test_reads_the_secret(self) -> None:
        self._settings("outbound-blocked-terms")
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"value": '["Falcon", " "]'}
        terms, client = self._fetch(resp)
        assert terms == ["Falcon"]
        assert "/secrets/outbound-blocked-terms" in client.get.call_args[0][0]

    def test_missing_secret_is_empty(self) -> None:
        self._settings("outbound-blocked-terms")
        assert self._fetch(MagicMock(status_code=404))[0] == []

    def test_forbidden_is_unavailable(self) -> None:
        from mcp_server.tools import outbound_check

        self._settings("outbound-blocked-terms")
        with pytest.raises(outbound_check.OutboundCheckUnavailable):
            self._fetch(MagicMock(status_code=403))

    def test_no_secret_configured(self) -> None:
        self._settings("")
        assert self._fetch(MagicMock(status_code=500))[0] == []


class TestWebSearchBlocked:
    def test_blocked_query_is_never_sent(self) -> None:
        from mcp_server.tools import outbound_check, web_search

        os.environ["FOUNDRY_PROJECT_ENDPOINT"] = "https://foundry.example"
        os.environ["BING_CONNECTION_ID"] = "conn"
        from stss_shared.config import get_settings

        get_settings.cache_clear()
        with (
            patch.object(outbound_check, "_fetch_terms", AsyncMock(return_value=["Falcon"])),
            patch.object(web_search, "AgentsClient") as agents,
            patch.object(web_search, "enforce", AsyncMock()),
            patch.object(web_search, "security_event") as event,
        ):
            result = asyncio.run(web_search.run({"query": "Falcon salaries"}, caller_oid=ALICE))

        assert result == {"error": outbound_check.BLOCKED_MESSAGE, "blocked": True}
        agents.assert_not_called()
        assert event.call_args[0][0] == "outbound_blocked"
        assert "Falcon" not in str(event.call_args)

    def test_research_agent_tells_the_user(self) -> None:
        from agents.specialist_research import app as research
        from stss_shared.message_bus import TaskMessage
        from mcp_server.tools import outbound_check

        mcp = MagicMock()
        mcp.call_tool = AsyncMock(
            return_value={"error": outbound_check.BLOCKED_MESSAGE, "blocked": True}
        )
        task = TaskMessage(
            task_id="t",
            session_id="s",
            source="supervisor",
            target="research",
            message_type="request",
            payload={"prompt": "Falcon salaries"},
        )
        with (
            patch.object(research, "McpClient", return_value=mcp),
            patch.object(research, "AoaiClient") as aoai,
        ):
            result = asyncio.run(research.handle_message_bus_task(task))

        assert result == {"content": outbound_check.BLOCKED_MESSAGE, "document_groups": []}
        aoai.assert_not_called()
