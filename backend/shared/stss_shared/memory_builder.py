"""Build long-term memory from conversations that turned long-term (plan phase 3).

Run once a day by the memory job (backend/memory_job, a scheduled Container
Apps job with its own identity; idempotent, so an overlapping run is harmless):

  for each conversation 10-90 days old (age = time since its last turn) of a
  user who opted in, not yet built for its latest turn:
    for each source agent: distil that agent's replies into a few facts,
      labelled with exactly that agent's reply labels
    from the user's own general prompts: a few facts about the user
      (labelled general, source "user")
    moderate, embed, store (memory_store.upsert), mark the conversation built
  then delete memory items whose conversation is gone or past retention

A conversation continued after day 10 is short-term again: its old items are
skipped at retrieval (context.py) and rebuilt, replacing them, when it turns
long-term again.

The job's identity (id-<prefix>-memory-builder) may read and write the
conversations table and write the memory index only, through the APIM
/tables, /search, /content-safety and /openai facades. The supervisor still
reads memory at each turn (memory_store.search) and deletes it with the
user's history.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from . import conversation_store, memory_store
from .config import get_settings
from .content_safety import moderate_text
from .conversation_store import Piece
from .labels import GENERAL, USER, Labels, combine

logger = logging.getLogger(__name__)

DAY = 86_400
MAX_CONVERSATIONS_PER_RUN = 200
MAX_SOURCE_CHARS = 20_000
MAX_FACTS = 5
FACT_CHARS = 300

DISTILL_SYSTEM = (
    "From the assistant's answers below, extract at most 5 short, standalone "
    "facts that could help answer the same user's future questions. One fact "
    "per line, no numbering, no commentary. Each fact must make sense on its "
    "own. If there are none, reply NONE."
)
USER_FACTS_SYSTEM = (
    "From the user's messages below, extract at most 3 short facts about the "
    "user themselves that would help answer their future questions (their "
    "role, team, location, preferences). One fact per line, no numbering. Do "
    "not repeat their questions. If there are none, reply NONE."
)


def _facts(text: str) -> list[str]:
    lines = [ln.strip(" -*•\t") for ln in str(text or "").splitlines()]
    facts = [ln[:FACT_CHARS] for ln in lines if ln and ln.upper() != "NONE"]
    return facts[:MAX_FACTS]


async def _distil(llm: Any, system: str, source: str) -> list[str]:
    reply = await llm.chat(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": source[-MAX_SOURCE_CHARS:]},
        ]
    )
    facts = _facts(reply)
    if facts and not (await moderate_text("\n".join(facts))).approved:
        logger.warning("Memory facts dropped (Content Safety)")
        return []
    return facts


def _groups(pieces: list[Piece]) -> dict[str, list[Piece]]:
    by_agent: dict[str, list[Piece]] = {}
    for p in pieces:
        if p.kind == "reply":
            by_agent.setdefault(p.labels.source_agent, []).append(p)
    return by_agent


async def build_conversation(oid: str, conversation_id: str, created: float, llm: Any) -> int:
    """Replace the conversation's memory items. Returns how many were stored."""
    pieces = await conversation_store.conversation_pieces(oid, conversation_id)
    items: list[tuple[str, Labels]] = []
    for agent, replies in sorted(_groups(pieces).items()):
        # One agent's replies only: the facts have exactly their labels (1.1).
        labels = combine(agent, [r.labels for r in replies])
        source = "\n".join(
            (f"Q: {r.question}\n" if r.question else "") + f"A: {r.text}" for r in replies
        )
        items += [(f, labels) for f in await _distil(llm, DISTILL_SYSTEM, source)]
    # Facts about the user, from their general prompts only.
    prompts = [
        p.text
        for p in pieces
        if p.kind == "prompt" and p.labels.sensitivity == GENERAL and not p.labels.document_groups
    ]
    if prompts:
        user = Labels(USER)
        items += [(f, user) for f in await _distil(llm, USER_FACTS_SYSTEM, "\n".join(prompts))]

    await memory_store.delete_conversation(oid, conversation_id)
    if not items:
        return 0
    embedded = [(text, labels, await llm.embed(text)) for text, labels in items]
    return await memory_store.upsert(oid, conversation_id, embedded, created=created)


async def build_memories(llm: Any = None, now: float | None = None) -> dict[str, int]:
    """One run: build what turned long-term, delete what is gone. Never raises."""
    s = get_settings()
    now = time.time() if now is None else now
    short = s.short_term_days * DAY
    retention = s.history_retention_days * DAY
    stats = {"built": 0, "items": 0, "failed": 0, "orphans": 0, "aborted": 0}
    try:
        conversations = await conversation_store.all_conversations()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Memory build skipped: %s", exc)
        stats["aborted"] = 1
        return stats

    opted_in: dict[str, bool] = {}
    for oid, conv, built_for in conversations:
        if stats["built"] + stats["failed"] >= MAX_CONVERSATIONS_PER_RUN:
            break  # the rest on the next run
        age = now - conv.updated_at
        if age < short or age > retention or built_for >= conv.updated_at:
            continue
        try:
            if oid not in opted_in:
                opted_in[oid] = await conversation_store.memory_enabled(oid)
            if not opted_in[oid]:
                continue
            if llm is None:
                from .aoai_client import AoaiClient

                llm = AoaiClient(managed_identity=True)
            stats["items"] += await build_conversation(
                oid, conv.conversation_id, conv.updated_at, llm
            )
            await conversation_store.mark_memory_built(oid, conv.conversation_id, conv.updated_at)
            stats["built"] += 1
        except Exception as exc:  # noqa: BLE001
            stats["failed"] += 1
            logger.warning("Memory of a conversation not built: %s", exc)

    existing = {
        (oid, conv.conversation_id)
        for oid, conv, _ in conversations
        if now - conv.updated_at <= retention
    }
    try:
        stats["orphans"] = await memory_store.delete_orphans(existing, now=now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Memory orphan cleanup failed: %s", exc)
    return stats
