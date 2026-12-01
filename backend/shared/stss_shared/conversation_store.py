"""Conversation history per user (plan phase 1: docs/plans/conversation-history-and-memory.md).

The supervisor's inbox worker records each completed turn here; the entry
agent's /conversations routes read and delete it for the signed-in user only.

Azure Table Storage, one partition per user (PartitionKey = the caller's Entra
object ID from the validated token, never from a request):

  c|<conversation>                              conversation: title, times,
                                                turn count, union labels
  t|<conversation>|<accepted ms>|<turn>         turn: prompt, combined answer
                                                (for display), its labels
  r|<conversation>|<accepted ms>|<turn>|<agent> one specialist's reply: the
                                                question it got, its answer,
                                                its labels (reused as context
                                                in phase 2, never blended)
  s|<conversation>|<agent>                      summary of that agent's replies
                                                in that conversation only, with
                                                their labels (phase 2: context
                                                from the user's other recent
                                                conversations)

  p|memory                                      the user's memory setting
                                                (opt-in, phase 3)

A turn row also holds the user's rating of its answer (feedback = "up" or
"down", feedback_at), shown again when the conversation is reopened. The
kept copy of each rating, with the turn's text and workflow, is
feedback_store.py's: it survives the conversation's deletion and the purge.

The turn row also carries the prompt's labels (prompt_sensitivity,
prompt_document_groups): the context its rewrite drew on and the replies it
got. Context assembly (context.py) reads turns, replies and summaries and
filters every piece with labels.may_receive.

Called over REST with the app's managed identity, like task_store.py, through
the same endpoint (TASK_STORE_ENDPOINT: the account's table endpoint or its
APIM facade). Without an endpoint (local dev, tests) records are kept
in-process.

Age = time since a conversation's last turn. The sidebar shows the last
HISTORY_SIDEBAR_DAYS, "Older conversations" the rest up to
HISTORY_RETENTION_DAYS; older conversations are never returned and are deleted
by purge_expired().
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from . import task_store
from .config import get_settings
from .labels import USER, Labels, highest

DAY = 86_400
RECENT = "recent"
OLDER = "older"
ALL = "all"

MAX_TEXT_CHARS = task_store.MAX_CONTENT_CHARS
TITLE_CHARS = 60
LIST_LIMIT = 50

# Answer ratings (thumbs up / down): on the turn row here, kept by feedback_store.
RATINGS = ("up", "down")

# Same rule as turn_context.valid_id (and APIM): safe in a RowKey, no "|".
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_OID = re.compile(r"^[A-Za-z0-9-]{1,64}$")


class ConversationStoreError(Exception):
    """The history could not be read or written."""


@dataclass
class AgentReply:
    agent: str
    question: str
    content: str
    labels: Labels


@dataclass
class Conversation:
    conversation_id: str
    title: str
    created_at: float
    updated_at: float
    turn_count: int
    sensitivity: str
    document_groups: list[str] = field(default_factory=list)

    def to_api(self) -> dict[str, Any]:
        return {
            "id": self.conversation_id,
            "title": self.title,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "turnCount": self.turn_count,
        }


@dataclass
class Piece:
    """A stored text that may be reused as context, with its labels."""

    kind: str  # "prompt", "reply", "summary" or "memory"
    conversation_id: str
    turn_id: str
    accepted_at: float
    text: str
    labels: Labels
    question: str = ""  # replies: the question the agent was given
    score: float = 0.0  # memory: search relevance

    @property
    def key(self) -> str:
        return f"{self.kind}|{self.conversation_id}|{self.turn_id}|{self.labels.source_agent}"


def valid_id(value: str) -> bool:
    return bool(value) and bool(_ID.match(value))


def _clip(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _title(prompt: str) -> str:
    prompt = " ".join(prompt.split())
    return prompt if len(prompt) <= TITLE_CHARS else prompt[:TITLE_CHARS] + "…"


def _ms(epoch: float) -> str:
    return f"{int(epoch * 1000):015d}"


def _conv_key(conversation_id: str) -> str:
    return f"c|{conversation_id}"


def _turn_prefix(conversation_id: str) -> str:
    return f"t|{conversation_id}|"


def _reply_prefix(conversation_id: str) -> str:
    return f"r|{conversation_id}|"


def _check_oid(oid: str) -> None:
    if not oid or not _OID.match(oid):
        raise ConversationStoreError("Invalid caller")


# --- Storage backends -------------------------------------------------------

_memory: dict[tuple[str, str], dict[str, Any]] = {}


def _endpoint() -> tuple[str, str] | None:
    s = get_settings()
    if not s.task_store_endpoint:
        return None
    return s.task_store_endpoint.rstrip("/"), s.conversation_store_table


def _quote_key(value: str) -> str:
    return quote(value.replace("'", "''"), safe="")


def _entity_url(base: str, table: str, pk: str, rk: str) -> str:
    return f"{base}/{table}(PartitionKey='{_quote_key(pk)}',RowKey='{_quote_key(rk)}')"


def _odata(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


async def _put(entity: dict[str, Any]) -> None:
    target = _endpoint()
    if target is None:
        _memory[(entity["PartitionKey"], entity["RowKey"])] = dict(entity)
        return
    base, table = target
    url = _entity_url(base, table, entity["PartitionKey"], entity["RowKey"])
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.put(url, json=entity, headers=await task_store._headers())
    except Exception as exc:  # noqa: BLE001
        raise ConversationStoreError(f"History write failed: {exc}") from exc
    if resp.status_code not in (200, 201, 204):
        raise ConversationStoreError(f"History write failed ({resp.status_code})")


async def _get(pk: str, rk: str) -> dict[str, Any] | None:
    target = _endpoint()
    if target is None:
        entity = _memory.get((pk, rk))
        return dict(entity) if entity else None
    base, table = target
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                _entity_url(base, table, pk, rk), headers=await task_store._headers()
            )
    except Exception as exc:  # noqa: BLE001
        raise ConversationStoreError(f"History read failed: {exc}") from exc
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise ConversationStoreError(f"History read failed ({resp.status_code})")
    return resp.json()


async def _delete(pk: str, rk: str) -> None:
    target = _endpoint()
    if target is None:
        _memory.pop((pk, rk), None)
        return
    base, table = target
    headers = {**await task_store._headers(), "If-Match": "*"}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.delete(_entity_url(base, table, pk, rk), headers=headers)
    except Exception as exc:  # noqa: BLE001
        raise ConversationStoreError(f"History delete failed: {exc}") from exc
    if resp.status_code not in (200, 204, 404):
        raise ConversationStoreError(f"History delete failed ({resp.status_code})")


async def _query(pk: str | None, prefix: str) -> list[dict[str, Any]]:
    """Entities whose RowKey starts with `prefix` (in partition `pk`, or all)."""
    # "|" is followed by "}" in ASCII: [prefix, prefix-with-last-char+1) is the range.
    upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
    target = _endpoint()
    if target is None:
        return [
            dict(e)
            for (p, r), e in sorted(_memory.items())
            if (pk is None or p == pk) and prefix <= r < upper
        ]
    base, table = target
    clauses = [f"RowKey ge {_odata(prefix)}", f"RowKey lt {_odata(upper)}"]
    if pk is not None:
        clauses.insert(0, f"PartitionKey eq {_odata(pk)}")
    params: dict[str, str] = {"$filter": " and ".join(clauses)}
    entities: list[dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            while True:
                resp = await client.get(
                    f"{base}/{table}()", params=params, headers=await task_store._headers()
                )
                if resp.status_code != 200:
                    raise ConversationStoreError(f"History query failed ({resp.status_code})")
                entities.extend(resp.json().get("value", []))
                next_pk = resp.headers.get("x-ms-continuation-NextPartitionKey")
                next_rk = resp.headers.get("x-ms-continuation-NextRowKey")
                if not next_pk:
                    break
                params["NextPartitionKey"] = next_pk
                if next_rk:
                    params["NextRowKey"] = next_rk
                else:
                    params.pop("NextRowKey", None)
    except ConversationStoreError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ConversationStoreError(f"History query failed: {exc}") from exc
    return entities


def _to_conversation(entity: dict[str, Any]) -> Conversation:
    return Conversation(
        conversation_id=str(entity.get("conversation_id", "")),
        title=str(entity.get("title", "")),
        created_at=float(entity.get("created_at", 0.0)),
        updated_at=float(entity.get("updated_at", 0.0)),
        turn_count=int(entity.get("turn_count", 0)),
        sensitivity=str(entity.get("sensitivity", "")),
        document_groups=json.loads(entity.get("document_groups") or "[]"),
    )


def _summary_prefix(conversation_id: str) -> str:
    return f"s|{conversation_id}|"


def _labels_of(entity: dict[str, Any], prefix: str = "") -> Labels:
    try:
        groups = json.loads(entity.get(f"{prefix}document_groups") or "[]")
    except (TypeError, json.JSONDecodeError):
        groups = None
    sensitivity = str(entity.get(f"{prefix}sensitivity") or "")
    if not isinstance(groups, list) or not sensitivity:
        # Unreadable labels: never reusable (restricted, an unknown group).
        return Labels(str(entity.get("source_agent", "")), ("<unreadable>",), "restricted")
    return Labels(
        source_agent=str(entity.get(f"{prefix}source_agent") or entity.get("source_agent", "")),
        document_groups=tuple(str(g) for g in groups),
        sensitivity=sensitivity,
    )


def _json_list(raw: Any) -> list[str]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return [str(v) for v in value] if isinstance(value, list) else []


def _labels_fields(labels: Labels) -> dict[str, Any]:
    return {
        "source_agent": labels.source_agent,
        "document_groups": json.dumps(list(labels.document_groups)),
        "sensitivity": labels.sensitivity,
    }


# --- Public API ---------------------------------------------------------------


async def record_turn(
    *,
    oid: str,
    conversation_id: str,
    turn_id: str,
    accepted_at: float,
    prompt: str,
    answer: str,
    answer_labels: Labels,
    replies: list[AgentReply],
    prompt_labels: Labels | None = None,
    memories: list[str] | None = None,
    now: float | None = None,
) -> None:
    """Store one completed turn, its specialists' replies, and the conversation row.

    `prompt_labels`: the prompt's labels (default general: a phase-1 turn, or
    one whose rewrite used no context). `memories`: the memory items the
    answer drew on, shown to the user ("Memories used").
    """
    _check_oid(oid)
    if not valid_id(conversation_id) or not valid_id(turn_id):
        raise ConversationStoreError("Invalid conversation or turn ID")
    now = time.time() if now is None else now
    stamp = f"{_ms(accepted_at)}|{turn_id}"

    await _put(
        {
            "PartitionKey": oid,
            "RowKey": _turn_prefix(conversation_id) + stamp,
            "conversation_id": conversation_id,
            "turn_id": turn_id,
            "accepted_at": float(accepted_at),
            "prompt": _clip(prompt),
            "answer": _clip(answer),
            "memories": json.dumps([_clip(m, 500) for m in (memories or [])][:10]),
            **_labels_fields(answer_labels),
            **{f"prompt_{k}": v for k, v in _labels_fields(prompt_labels or Labels(USER)).items()},
        }
    )
    for reply in replies:
        await _put(
            {
                "PartitionKey": oid,
                "RowKey": f"{_reply_prefix(conversation_id)}{stamp}|{reply.agent}",
                "conversation_id": conversation_id,
                "turn_id": turn_id,
                "accepted_at": float(accepted_at),
                "question": _clip(reply.question),
                "content": _clip(reply.content),
                **_labels_fields(reply.labels),
            }
        )

    existing = await _get(oid, _conv_key(conversation_id))
    previous = _to_conversation(existing) if existing else None
    groups = sorted(
        set(previous.document_groups if previous else []) | set(answer_labels.document_groups)
    )
    await _put(
        {
            "PartitionKey": oid,
            "RowKey": _conv_key(conversation_id),
            "conversation_id": conversation_id,
            # The title follows the latest prompt (as the sidebar always did).
            "title": _title(prompt),
            "created_at": float(previous.created_at if previous else now),
            "updated_at": float(now),
            "turn_count": int((previous.turn_count if previous else 0) + 1),
            "sensitivity": highest(
                [answer_labels.sensitivity] + ([previous.sensitivity] if previous else [])
            ),
            "document_groups": json.dumps(groups),
        }
    )


def _in_window(conv: Conversation, window: str, now: float) -> bool:
    s = get_settings()
    age = now - conv.updated_at
    if age > s.history_retention_days * DAY:
        return False
    recent = age <= s.history_sidebar_days * DAY
    if window == RECENT:
        return recent
    if window == OLDER:
        return not recent
    return True


async def list_conversations(
    oid: str, window: str = RECENT, now: float | None = None
) -> list[Conversation]:
    """The caller's conversations in `window`, newest first (at most LIST_LIMIT)."""
    _check_oid(oid)
    now = time.time() if now is None else now
    convs = [_to_conversation(e) for e in await _query(oid, "c|")]
    convs = [c for c in convs if _in_window(c, window, now)]
    convs.sort(key=lambda c: c.updated_at, reverse=True)
    return convs[:LIST_LIMIT]


async def get_conversation(
    oid: str, conversation_id: str, now: float | None = None
) -> tuple[Conversation, list[dict[str, Any]]] | None:
    """The caller's conversation and its turns (oldest first); None if not theirs."""
    _check_oid(oid)
    if not valid_id(conversation_id):
        return None
    now = time.time() if now is None else now
    entity = await _get(oid, _conv_key(conversation_id))
    if entity is None:
        return None
    conv = _to_conversation(entity)
    if not _in_window(conv, ALL, now):
        return None
    turns = [
        {
            "turnId": str(e.get("turn_id", "")),
            "acceptedAt": float(e.get("accepted_at", 0.0)),
            "prompt": str(e.get("prompt", "")),
            "answer": str(e.get("answer", "")),
            "memories": _json_list(e.get("memories")),
            "rating": e.get("feedback") if e.get("feedback") in RATINGS else None,
        }
        for e in await _query(oid, _turn_prefix(conversation_id))
    ]
    turns.sort(key=lambda t: t["acceptedAt"])
    return conv, turns


async def _delete_one(oid: str, conversation_id: str) -> None:
    for prefix in (
        _turn_prefix(conversation_id),
        _reply_prefix(conversation_id),
        _summary_prefix(conversation_id),
    ):
        for e in await _query(oid, prefix):
            await _delete(oid, str(e["RowKey"]))
    await _delete(oid, _conv_key(conversation_id))


async def delete_conversation(oid: str, conversation_id: str) -> bool:
    """Delete the caller's conversation and everything stored with it."""
    _check_oid(oid)
    if not valid_id(conversation_id):
        return False
    if await _get(oid, _conv_key(conversation_id)) is None:
        return False
    await _delete_one(oid, conversation_id)
    return True


async def delete_conversations(oid: str, scope: str, now: float | None = None) -> int:
    """Delete the caller's conversations: `recent` (the sidebar's) or `all`."""
    _check_oid(oid)
    now = time.time() if now is None else now
    window = RECENT if scope == RECENT else None
    count = 0
    for e in await _query(oid, "c|"):
        conv = _to_conversation(e)
        if window and not _in_window(conv, window, now):
            continue
        await _delete_one(oid, conv.conversation_id)
        count += 1
    return count


async def purge_expired(now: float | None = None) -> int:
    """Delete every user's conversations older than the retention. Idempotent."""
    now = time.time() if now is None else now
    cutoff = now - get_settings().history_retention_days * DAY
    count = 0
    for e in await _query(None, "c|"):
        conv = _to_conversation(e)
        if conv.updated_at < cutoff:
            await _delete_one(str(e["PartitionKey"]), conv.conversation_id)
            count += 1
    return count


# --- Context (phase 2) -------------------------------------------------------


async def conversation_pieces(oid: str, conversation_id: str) -> list[Piece]:
    """The prompts and agent replies of the caller's conversation, oldest first.

    Combined answers are not pieces: they blend agents (plan 1.1).
    """
    _check_oid(oid)
    if not valid_id(conversation_id):
        return []
    pieces: list[Piece] = []
    for e in await _query(oid, _turn_prefix(conversation_id)):
        pieces.append(
            Piece(
                kind="prompt",
                conversation_id=conversation_id,
                turn_id=str(e.get("turn_id", "")),
                accepted_at=float(e.get("accepted_at", 0.0)),
                text=str(e.get("prompt", "")),
                # Phase-1 turns have no prompt labels: their prompts used no context.
                labels=_labels_of(e, "prompt_") if e.get("prompt_sensitivity") else Labels(USER),
            )
        )
    for e in await _query(oid, _reply_prefix(conversation_id)):
        pieces.append(
            Piece(
                kind="reply",
                conversation_id=conversation_id,
                turn_id=str(e.get("turn_id", "")),
                accepted_at=float(e.get("accepted_at", 0.0)),
                text=str(e.get("content", "")),
                question=str(e.get("question", "")),
                labels=_labels_of(e),
            )
        )
    order = {"prompt": 0, "reply": 1}
    pieces.sort(key=lambda p: (p.accepted_at, order[p.kind], p.labels.source_agent))
    return pieces


async def put_summary(
    oid: str, conversation_id: str, agent: str, text: str, labels: Labels, updated_at: float
) -> None:
    """Store the summary of `agent`'s replies in one conversation (its labels only)."""
    _check_oid(oid)
    if not valid_id(conversation_id) or not valid_id(agent):
        raise ConversationStoreError("Invalid conversation or agent")
    await _put(
        {
            "PartitionKey": oid,
            "RowKey": _summary_prefix(conversation_id) + agent,
            "conversation_id": conversation_id,
            "updated_at": float(updated_at),
            "summary": _clip(text),
            **_labels_fields(labels),
        }
    )


async def recent_summaries(oid: str, *, since: float, exclude: str = "") -> list[Piece]:
    """Summaries of the caller's conversations updated since `since`, newest first."""
    _check_oid(oid)
    pieces = [
        Piece(
            kind="summary",
            conversation_id=str(e.get("conversation_id", "")),
            turn_id="",
            accepted_at=float(e.get("updated_at", 0.0)),
            text=str(e.get("summary", "")),
            labels=_labels_of(e),
        )
        for e in await _query(oid, "s|")
    ]
    pieces = [p for p in pieces if p.accepted_at >= since and p.conversation_id != exclude]
    pieces.sort(key=lambda p: p.accepted_at, reverse=True)
    return pieces


# --- Memory (phase 3) ----------------------------------------------------------


def _stored(entity: dict[str, Any]) -> dict[str, Any]:
    """An entity as read, without the service's metadata, ready to write back."""
    return {k: v for k, v in entity.items() if not k.startswith(("odata.", "Timestamp"))}


# --- Answer ratings (kept by feedback_store) --------------------------------


@dataclass
class TurnRecord:
    """One stored turn with its specialists' replies (what a rating keeps)."""

    entity: dict[str, Any]
    replies: list[dict[str, Any]]

    def snapshot(self) -> dict[str, Any]:
        """The turn's text, labels and workflow steps, as the user saw them."""
        e = self.entity
        return {
            "conversation_id": str(e.get("conversation_id", "")),
            "turn_id": str(e.get("turn_id", "")),
            "accepted_at": float(e.get("accepted_at", 0.0)),
            "question": str(e.get("prompt", "")),
            "answer": str(e.get("answer", "")),
            "question_labels": (
                _labels_of(e, "prompt_") if e.get("prompt_sensitivity") else Labels(USER)
            ).to_dict(),
            "answer_labels": _labels_of(e).to_dict(),
            "memories": _json_list(e.get("memories")),
            # The specialists the supervisor routed to, in the order they were stored.
            "steps": [
                {
                    # RowKey r|<conversation>|<ms>|<turn>|<agent>
                    "agent": str(r.get("RowKey", "")).rsplit("|", 1)[-1],
                    "question": str(r.get("question", "")),
                    "answer": str(r.get("content", "")),
                    "labels": _labels_of(r).to_dict(),
                }
                for r in self.replies
            ],
        }


async def find_turn(oid: str, conversation_id: str, turn_id: str) -> TurnRecord | None:
    """The caller's turn and its replies; None if not in the caller's history."""
    _check_oid(oid)
    if not valid_id(conversation_id) or not valid_id(turn_id):
        return None
    turn = next(
        (
            e
            for e in await _query(oid, _turn_prefix(conversation_id))
            if str(e.get("turn_id", "")) == turn_id
        ),
        None,
    )
    if turn is None:
        return None
    replies = [
        e
        for e in await _query(oid, _reply_prefix(conversation_id))
        if str(e.get("turn_id", "")) == turn_id
    ]
    return TurnRecord(entity=turn, replies=replies)


async def set_turn_rating(turn: TurnRecord, rating: str | None, now: float) -> None:
    """Show `rating` on the turn row (None clears it)."""
    if rating is not None and rating not in RATINGS:
        raise ValueError(f"rating must be one of {RATINGS} or None")
    entity = _stored(turn.entity)
    if rating is None:
        entity.pop("feedback", None)
        entity.pop("feedback_at", None)
    else:
        entity["feedback"] = rating
        entity["feedback_at"] = float(now)
    await _put(entity)


MEMORY_SETTING = "p|memory"


async def memory_enabled(oid: str) -> bool:
    """Has the caller opted in to long-term memory? (Off by default: M6.)"""
    _check_oid(oid)
    entity = await _get(oid, MEMORY_SETTING)
    return bool(entity and entity.get("enabled"))


async def set_memory_enabled(oid: str, enabled: bool, now: float | None = None) -> None:
    _check_oid(oid)
    await _put(
        {
            "PartitionKey": oid,
            "RowKey": MEMORY_SETTING,
            "enabled": bool(enabled),
            "updated_at": float(time.time() if now is None else now),
        }
    )


async def all_conversations() -> list[tuple[str, Conversation, float]]:
    """Every user's conversations: (oid, conversation, memory built for updated_at)."""
    return [
        (
            str(e["PartitionKey"]),
            _to_conversation(e),
            float(e.get("memory_built_at") or 0.0),
        )
        for e in await _query(None, "c|")
    ]


async def mark_memory_built(oid: str, conversation_id: str, updated_at: float) -> None:
    """Record that memory was built from the conversation as of `updated_at`.

    A later turn rewrites the row without this mark: memory is then rebuilt
    when the conversation is long-term again.
    """
    _check_oid(oid)
    entity = await _get(oid, _conv_key(conversation_id))
    if entity is None or float(entity.get("updated_at", 0.0)) != float(updated_at):
        return  # deleted, or continued since: not marked
    entity = _stored(entity)
    entity["memory_built_at"] = float(updated_at)
    await _put(entity)
