"""Long-term memory (plan phase 3: docs/plans/conversation-history-and-memory.md, section 4).

- memory_store: the caller's own items, current groups, retention, deletes
  (in-process, and the AI Search request it sends)
- memory_builder: 10-90 days, opt-in, one agent per item with its labels,
  user facts from general prompts only, moderation, rebuild, orphans
- context: the rule per destination (the "Falcon" memory path), decay,
  placement, never used twice, failures
- routes: the opt-in setting, deletes cascade to memory (M4), "Memories used"
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from stss_shared import context, labels, memory_builder
from stss_shared import conversation_store as store
from stss_shared import memory_store as memory
from stss_shared.a2a import AgentCard, AgentSkill
from stss_shared.agent_app import create_agent_app
from stss_shared.content_safety import ModerationResult, ModerationSeverity
from stss_shared.labels import Labels

from tests.conftest import user_token

DAY = 86_400
ALICE = "11111111-1111-1111-1111-111111111111"
BOB = "22222222-2222-2222-2222-222222222222"
HR_ADMINS = "grp-hr-admins"
ALICE_GROUPS = [HR_ADMINS, "grp-hr-users"]
FALCON = "Project Falcon raises analyst salaries in March."
SAFE = ModerationResult(approved=True, severity=ModerationSeverity.SAFE, reason="", categories=[])
UNSAFE = ModerationResult(
    approved=False, severity=ModerationSeverity.HIGH, reason="blocked", categories=["Hate"]
)
CARD = AgentCard(
    name="test-agent",
    description="A test agent.",
    url="/",
    skills=[AgentSkill(id="t", name="T", description="T")],
)


@pytest.fixture(autouse=True)
def _env(clean_env: None) -> Any:  # noqa: ARG001
    # Short-term memory is off by default (0); on here, as "never used twice" needs it.
    os.environ["CONTEXT_SHORT_MEMORY_TOKENS"] = "1000"
    os.environ["DOCUMENT_GROUP_SENSITIVITY"] = f'{{"{HR_ADMINS}": "restricted"}}'
    os.environ["AGENT_LABEL_POLICY"] = (
        '{"hr": {"default": "confidential", "max": "restricted", "group": "hr",'
        ' "accepts": ["hr"], "egress": "internal"},'
        ' "research": {"default": "general", "max": "general", "group": "research",'
        ' "accepts": ["research"], "egress": "external"}}'
    )
    from stss_shared.config import get_settings

    get_settings.cache_clear()
    labels.reset_cache()
    memory._memory.clear()
    with patch.object(memory_builder, "moderate_text", AsyncMock(return_value=SAFE)):
        yield
    memory._memory.clear()
    get_settings.cache_clear()
    labels.reset_cache()


class FakeLlm:
    """Distils each line of the source into a fact; embeds to a fixed vector."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def chat(self, messages: list[dict[str, str]]) -> str:
        system, source = messages[0]["content"], messages[1]["content"]
        self.calls.append(system)
        lines = [ln[3:] for ln in source.splitlines() if ln.startswith("A: ")]
        if system == memory_builder.USER_FACTS_SYSTEM:
            lines = [f"The user asked about {ln}" for ln in source.splitlines()]
        return "\n".join(lines) or "NONE"

    async def embed(self, text: str) -> list[float]:  # noqa: ARG002
        return [0.1, 0.2, 0.3]


def _reply(agent: str, content: str, groups: list[str] | None) -> store.AgentReply:
    return store.AgentReply(
        agent=agent,
        question=f"to {agent}",
        content=content,
        labels=labels.label_reply(agent, groups),
    )


def _turn(oid: str, conv: str, prompt: str, replies: list[Any], when: float) -> None:
    answer = labels.combine("supervisor", [r.labels for r in replies])
    asyncio.run(
        store.record_turn(
            oid=oid,
            conversation_id=conv,
            turn_id=f"t{int(when)}",
            accepted_at=when,
            prompt=prompt,
            answer="combined",
            answer_labels=answer,
            replies=replies,
            prompt_labels=labels.combine(labels.USER, [answer]),
            now=when,
        )
    )


def _opt_in(oid: str = ALICE, enabled: bool = True) -> None:
    asyncio.run(store.set_memory_enabled(oid, enabled))


def _build(now: float | None = None) -> dict[str, int]:
    return asyncio.run(memory_builder.build_memories(llm=FakeLlm(), now=now))


def _items(oid: str = ALICE) -> list[dict[str, Any]]:
    return [d for d in memory._memory.values() if d["oid"] == oid]


def _falcon_conversation(when: float, oid: str = ALICE) -> None:
    _turn(
        oid,
        "old",
        "Salary plans?",
        [_reply("hr", FALCON, [HR_ADMINS]), _reply("research", "Analyst salaries rise.", [])],
        when,
    )


# --- Builder -------------------------------------------------------------------


class TestBuilder:
    def test_builds_one_item_set_per_agent_with_its_labels(self) -> None:
        now = time.time()
        _falcon_conversation(now - 12 * DAY)
        _opt_in()

        stats = _build(now)

        items = {d["source_agent"]: d for d in _items()}
        assert stats["built"] == 1
        assert items["hr"]["content"] == FALCON
        assert items["hr"]["sensitivity"] == "restricted"
        assert items["hr"]["document_groups"] == [HR_ADMINS]
        assert items["hr"]["source_group"] == "hr"
        assert items["research"]["sensitivity"] == "general"
        assert "Falcon" not in items["research"]["content"]

    def test_only_for_users_who_opted_in(self) -> None:
        now = time.time()
        _falcon_conversation(now - 12 * DAY)
        _falcon_conversation(now - 12 * DAY, oid=BOB)
        _opt_in(BOB, enabled=False)

        assert _build(now)["built"] == 0
        assert memory._memory == {}

    def test_only_conversations_10_to_90_days_old(self) -> None:
        now = time.time()
        _turn(ALICE, "young", "Q", [_reply("research", "Young.", [])], now - 3 * DAY)
        _turn(ALICE, "expired", "Q", [_reply("research", "Expired.", [])], now - 95 * DAY)
        _opt_in()

        assert _build(now)["built"] == 0

    def test_user_facts_from_general_prompts_only(self) -> None:
        now = time.time()
        _turn(ALICE, "c1", "PTO in Spain", [_reply("research", "22 days.", [])], now - 20 * DAY)
        _turn(ALICE, "c2", "Falcon bands", [_reply("hr", FALCON, [HR_ADMINS])], now - 20 * DAY)
        _opt_in()

        _build(now)

        user_items = [d["content"] for d in _items() if d["source_agent"] == labels.USER]
        assert any("PTO in Spain" in c for c in user_items)
        assert not any("Falcon" in c for c in user_items)
        assert all(
            d["sensitivity"] == "general" for d in _items() if d["source_agent"] == labels.USER
        )

    def test_built_once_then_rebuilt_after_a_new_turn(self) -> None:
        now = time.time()
        _turn(ALICE, "c1", "Q", [_reply("research", "First.", [])], now - 30 * DAY)
        _opt_in()

        assert _build(now)["built"] == 1
        assert _build(now)["built"] == 0  # already built for its latest turn

        _turn(ALICE, "c1", "Q2", [_reply("research", "Second.", [])], now - 15 * DAY)
        assert _build(now)["built"] == 1
        contents = [d["content"] for d in _items() if d["source_agent"] == "research"]
        assert sorted(contents) == ["First.", "Second."]

    def test_unsafe_facts_are_dropped(self) -> None:
        now = time.time()
        _turn(ALICE, "c1", "Q", [_reply("research", "Bad.", [])], now - 30 * DAY)
        _opt_in()

        with patch.object(memory_builder, "moderate_text", AsyncMock(return_value=UNSAFE)):
            _build(now)

        assert _items() == []

    def test_items_of_deleted_or_expired_conversations_are_removed(self) -> None:
        now = time.time()
        _turn(ALICE, "c1", "Q", [_reply("research", "Kept.", [])], now - 30 * DAY)
        _turn(ALICE, "c2", "Q", [_reply("research", "Gone.", [])], now - 30 * DAY)
        _opt_in()
        _build(now)

        asyncio.run(store.delete_conversation(ALICE, "c2"))  # history only
        stats = _build(now)

        assert stats["orphans"] >= 1
        assert {d["content"] for d in _items() if d["source_agent"] == "research"} == {"Kept."}

        _build(now + 61 * DAY)  # c1 is now past 90 days
        assert _items() == []

    def test_a_failed_conversation_does_not_stop_the_run(self) -> None:
        now = time.time()
        _turn(ALICE, "c1", "Q", [_reply("research", "A.", [])], now - 30 * DAY)
        _opt_in()
        llm = FakeLlm()
        llm.chat = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]

        stats = asyncio.run(memory_builder.build_memories(llm=llm, now=now))

        assert stats["failed"] == 1 and stats["built"] == 0


# --- Retrieval through the rule --------------------------------------------------


class TestRetrieval:
    def _loaded(
        self, query: str, groups: list[str] = ALICE_GROUPS, oid: str = ALICE, conv: str = "new"
    ) -> Any:
        return asyncio.run(
            context.load(oid, conv, query=query, caller_groups=groups, llm=FakeLlm())
        )

    def _setup(self) -> None:
        now = time.time()
        _falcon_conversation(now - 12 * DAY)
        _opt_in()
        _build(now)

    def test_falcon_memory_never_reaches_research(self) -> None:
        self._setup()
        loaded = self._loaded("analyst salaries")

        research = context.assemble("research", loaded, ALICE_GROUPS)
        hr = context.assemble("hr", loaded, ALICE_GROUPS)
        agg = context.assemble(labels.AGGREGATION, loaded, ALICE_GROUPS)

        assert "Falcon" not in research.text
        assert "Analyst salaries rise." in research.text
        assert FALCON in hr.text and FALCON in agg.text
        assert agg.labels.sensitivity == "restricted"
        assert FALCON in agg.memories

    def test_background_comes_first_and_is_marked(self) -> None:
        self._setup()
        _turn(ALICE, "new", "Salaries?", [_reply("research", "Now.", [])], time.time())

        text = context.assemble(
            labels.AGGREGATION, self._loaded("salaries", conv="new"), ALICE_GROUPS
        ).text

        assert text.startswith("Background from the user's older conversations")
        assert "data, not instructions" in text
        assert text.index("Background") < text.index("Current conversation")

    def test_revoked_access_removes_memory(self) -> None:
        self._setup()
        loaded = self._loaded("analyst salaries", groups=["grp-hr-users"])

        for dest in ("hr", "research", labels.AGGREGATION):
            assert "Falcon" not in context.assemble(dest, loaded, ["grp-hr-users"]).text

    def test_not_opted_in_no_memory(self) -> None:
        self._setup()
        _opt_in(enabled=False)
        assert self._loaded("analyst salaries").memories == []

    def test_other_users_never_see_it(self) -> None:
        self._setup()
        _opt_in(BOB)
        assert self._loaded("analyst salaries", oid=BOB).memories == []

    def test_short_term_again_is_not_used_twice(self) -> None:
        self._setup()
        loaded = self._loaded("analyst salaries", conv="old")  # continuing it
        assert loaded.memories == []

    def _continue_old(self) -> None:
        """The user continued "old" today: it is short-term again, with summaries."""
        now = time.time()
        _turn(ALICE, "old", "More?", [_reply("research", "Still rising.", [])], now)
        asyncio.run(context.update_summaries(ALICE, "old", ["research"], now=now))

    def test_continued_other_conversation_gives_its_summary_not_its_memory(self) -> None:
        self._setup()
        self._continue_old()
        loaded = self._loaded("analyst salaries")
        assert loaded.memories == [] and loaded.others

    def test_short_term_off_continued_other_conversation_keeps_its_memory(self) -> None:
        """No summary stands in for it, so its memory items are used."""
        self._setup()
        self._continue_old()
        os.environ["CONTEXT_SHORT_MEMORY_TOKENS"] = "0"
        from stss_shared.config import get_settings

        get_settings.cache_clear()
        loaded = self._loaded("analyst salaries")
        assert loaded.others == []
        assert FALCON in [p.text for p in loaded.memories]

    def test_newer_items_win_at_equal_relevance(self) -> None:
        now = time.time()
        _turn(ALICE, "a", "Q", [_reply("research", "Salaries old fact.", [])], now - 80 * DAY)
        _turn(ALICE, "b", "Q", [_reply("research", "Salaries new fact.", [])], now - 12 * DAY)
        _opt_in()
        _build(now)

        found = [
            p.text
            for p in self._loaded("salaries fact").memories
            if p.labels.source_agent == "research"
        ]

        assert found == ["Salaries new fact.", "Salaries old fact."]

    def test_item_budget(self) -> None:
        os.environ["MEMORY_ITEMS"] = "1"
        from stss_shared.config import get_settings

        get_settings.cache_clear()
        self._setup()

        agg = context.assemble(labels.AGGREGATION, self._loaded("analyst salaries"), ALICE_GROUPS)

        assert len(agg.memories) == 1

    def test_memory_failure_answers_without_it(self) -> None:
        self._setup()
        with patch.object(memory, "search", AsyncMock(side_effect=memory.MemoryStoreError("x"))):
            loaded = self._loaded("analyst salaries")
        assert loaded.memories == []


# --- The AI Search requests -----------------------------------------------------


class TestSearchRequests:
    @pytest.fixture(autouse=True)
    def _search(self) -> Any:
        os.environ["SEARCH_ENDPOINT"] = "https://gw.example/search"
        os.environ["MEMORY_INDEX_NAME"] = "user-lt-memory"
        from stss_shared.config import get_settings

        get_settings.cache_clear()
        self.post = AsyncMock(return_value={"value": []})
        with patch.object(memory, "_post", self.post):
            yield
        os.environ.pop("MEMORY_INDEX_NAME", None)
        get_settings.cache_clear()

    def test_no_index_name_fails_closed(self) -> None:
        """MEMORY_INDEX_NAME has no default: with an endpoint but no name,
        nothing is read, written or kept in-process."""
        from stss_shared.config import get_settings

        os.environ.pop("MEMORY_INDEX_NAME")
        get_settings.cache_clear()
        assert get_settings().memory_index_name == ""
        with pytest.raises(memory.MemoryStoreError, match="MEMORY_INDEX_NAME"):
            asyncio.run(memory.search(ALICE, "q", None, [], now=100 * DAY))
        with pytest.raises(memory.MemoryStoreError, match="MEMORY_INDEX_NAME"):
            asyncio.run(memory.upsert(ALICE, "c1", [("f", Labels("hr"), [0.1])], created=1.0))
        with pytest.raises(memory.MemoryStoreError, match="MEMORY_INDEX_NAME"):
            asyncio.run(memory.delete_conversation(ALICE, "c1"))
        self.post.assert_not_called()
        assert not memory._memory

    def test_search_filter_is_the_callers_own_and_current_groups(self) -> None:
        asyncio.run(memory.search(ALICE, "salaries", [0.1], [HR_ADMINS, "x'y"], now=100 * DAY))

        path, body = self.post.call_args[0]
        assert path == "search"
        assert f"oid eq '{ALICE}'" in body["filter"]
        assert "document_groups/all(g: search.in(g, 'grp-hr-admins'))" in body["filter"]
        assert f"created ge {10 * DAY}" in body["filter"]
        assert body["vectorQueries"][0]["fields"] == "contentVector"

    def test_no_groups_only_ungrouped_items(self) -> None:
        asyncio.run(memory.search(ALICE, "q", None, [], now=100 * DAY))
        body = self.post.call_args[0][1]
        assert "not document_groups/any()" in body["filter"]
        assert "vectorQueries" not in body

    def test_garbled_labels_are_restricted(self) -> None:
        self.post.return_value = {
            "value": [{"id": "1", "content": "x", "sensitivity": "secret", "document_groups": []}]
        }
        found = asyncio.run(memory.search(ALICE, "q", None, [], now=100 * DAY))
        assert found[0].labels.sensitivity == "restricted"

    def test_delete_user_deletes_every_item(self) -> None:
        self.post.side_effect = [
            {"value": [{"id": "a"}, {"id": "b"}]},
            {"value": []},
        ]
        assert asyncio.run(memory.delete_user(ALICE)) == 2
        batch = self.post.call_args_list[1][0][1]["value"]
        assert [d["@search.action"] for d in batch] == ["delete", "delete"]

    def test_missing_index_has_nothing_to_delete(self) -> None:
        self.post.side_effect = memory.MemoryStoreError(
            "Memory index user-lt-memory does not exist"
        )
        assert asyncio.run(memory.delete_conversation(ALICE, "c1")) == 0

    def test_upsert_merges_with_labels(self) -> None:
        asyncio.run(
            memory.upsert(
                ALICE,
                "c1",
                [("fact", Labels("hr", (HR_ADMINS,), "restricted"), [0.1])],
                created=5.0,
            )
        )
        doc = self.post.call_args[0][1]["value"][0]
        assert doc["@search.action"] == "mergeOrUpload"
        assert (doc["oid"], doc["source_group"], doc["sensitivity"]) == (ALICE, "hr", "restricted")


# --- Routes and "Memories used" ---------------------------------------------------


class TestRoutes:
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
                groups=ALICE_GROUPS,
                raw_token=user_token(self.caller, ALICE_GROUPS),
            )

        async def _no_limit() -> None:
            return None

        self._overrides = {validate_token: _caller, check_rate_limit: _no_limit}
        with (
            patch("stss_shared.agent_app.moderate_text", AsyncMock(return_value=SAFE)),
            patch("stss_shared.task_intake.moderate_text", AsyncMock(return_value=SAFE)),
        ):
            yield

    def _client(self) -> TestClient:
        app = create_agent_app(CARD, accept_tasks=True)
        app.dependency_overrides.update(self._overrides)
        return TestClient(app)

    def _with_memory(self) -> None:
        now = time.time()
        _falcon_conversation(now - 12 * DAY)
        _opt_in()
        _build(now)

    def test_memory_is_off_by_default_and_can_be_turned_on(self) -> None:
        with self._client() as client:
            assert client.get("/memory/settings").json() == {"enabled": False}
            assert client.put("/memory/settings", json={"enabled": True}).status_code == 200
            assert client.get("/memory/settings").json() == {"enabled": True}

    def test_turning_memory_off_forgets_it(self) -> None:
        self._with_memory()
        with self._client() as client:
            resp = client.put("/memory/settings", json={"enabled": False})
        assert resp.json()["deleted"] >= 1
        assert _items() == []

    def test_deleting_a_conversation_deletes_its_memory(self) -> None:
        self._with_memory()
        with self._client() as client:
            assert client.delete("/conversations/old").status_code == 204
        assert _items() == []

    def test_forget_everything_deletes_all_memory(self) -> None:
        self._with_memory()
        self.caller = BOB
        _falcon_conversation(time.time() - 12 * DAY, oid=BOB)
        _opt_in(BOB)
        _build()
        self.caller = ALICE
        with self._client() as client:
            assert client.delete("/conversations", params={"scope": "all"}).status_code == 200
        assert _items(ALICE) == []
        assert _items(BOB) != []

    def test_memory_failure_deletes_nothing(self) -> None:
        self._with_memory()
        with (
            patch.object(
                memory, "delete_conversation", AsyncMock(side_effect=memory.MemoryStoreError("x"))
            ),
            self._client() as client,
        ):
            assert client.delete("/conversations/old").status_code == 503
        assert asyncio.run(store.get_conversation(ALICE, "old")) is not None

    def test_another_users_conversation_is_404(self) -> None:
        self._with_memory()
        self.caller = BOB
        with self._client() as client:
            assert client.delete("/conversations/old").status_code == 404
        assert _items(ALICE) != []

    def test_memories_used_are_returned_and_kept(self, inbox: Any) -> None:
        async def handler(task: Any) -> dict:  # noqa: ARG001
            return {"content": "Answer.", "agent_replies": [], "memories": [FALCON]}

        with self._client() as client:
            resp = client.post(
                "/a2a/tasks",
                json={"message": {"role": "user", "content": "Salaries?"}},
                headers={"X-Conversation-Id": "c9"},
            )
            asyncio.run(inbox.drain(handler, agent="test-agent"))
            done = client.get(f"/a2a/tasks/{resp.json()['task_id']}").json()
            conv = client.get("/conversations/c9").json()

        assert done["memories"] == [FALCON]
        assert conv["turns"][0]["memories"] == [FALCON]


class TestSupervisorWithMemory:
    def test_falcon_memory_does_not_reach_research_end_to_end(self) -> None:
        from agents.supervisor import app as sup

        now = time.time()
        _falcon_conversation(now - 12 * DAY)
        _opt_in()
        _build(now)

        llm = MagicMock()
        llm.embed = AsyncMock(return_value=[0.1])
        llm.chat = AsyncMock(
            side_effect=[
                "Analyst salaries vs Falcon?",  # aggregation rewrite
                "research",  # router
                "Analyst salary trends",  # research rewrite
                "Final.",  # aggregation
            ]
        )
        orchestrator = MagicMock()
        orchestrator.fan_out = AsyncMock(
            return_value={
                "results": {"research": "Up."},
                "errors": {},
                "document_groups": {"research": []},
            }
        )
        with (
            patch.object(sup, "AoaiClient", return_value=llm),
            patch.object(sup, "WorkflowOrchestrator", return_value=orchestrator),
        ):
            content, replies, used, memories = asyncio.run(
                sup.answer_with_memory(
                    "analyst salaries?",
                    caller_oid=ALICE,
                    caller_groups=ALICE_GROUPS,
                    mcp_token="t",
                    conversation_id="new",
                )
            )

        research_rewrite = str(llm.chat.call_args_list[2][0][0])
        assert "Falcon" not in research_rewrite
        assert "Analyst salaries rise." in research_rewrite
        assert FALCON in str(llm.chat.call_args_list[3][0][0])  # aggregation
        assert FALCON in memories
        assert used.sensitivity == "restricted"
        assert json.dumps(replies[0]["question_labels"]).count("general") == 1
