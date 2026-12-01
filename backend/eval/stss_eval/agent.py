"""The deployed agents, called as the chatbot calls them (APIM /supervisor).

POST /a2a/tasks queues the question (202 + task ID), GET /a2a/tasks/{id} is
polled until the answer is ready. The runner sends its own X-Turn-Id, so the
turn's spans can be found in Phoenix by turn.id, and no X-Conversation-Id:
eval questions are not added to the operator's conversation history.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from typing import Any

import httpx

PENDING = ("submitted", "working")


class AgentClient:
    def __init__(
        self,
        api_url: str,
        token: Callable[[], str],
        timeout_s: float = 240,
        poll_s: float = 2,
        http: httpx.Client | None = None,
    ) -> None:
        self._api_url = api_url.rstrip("/")
        self._token = token
        self._timeout_s = timeout_s
        self._poll_s = poll_s
        self._http = http or httpx.Client(timeout=60)

    def _headers(self, turn_id: str = "") -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._token()}"}
        if turn_id:
            headers["X-Turn-Id"] = turn_id
        return headers

    def ask(self, question: str) -> dict[str, Any]:
        """{answer, status, turn_id, task_id, duration_ms}.

        status: completed | failed | blocked (Content Safety) | timeout.
        """
        turn_id = f"eval-{uuid.uuid4()}"
        started = time.monotonic()
        resp = self._http.post(
            f"{self._api_url}/a2a/tasks",
            json={"turn_id": turn_id, "message": {"role": "user", "content": question}},
            headers=self._headers(turn_id),
        )
        turn_id = resp.headers.get("X-Turn-Id", turn_id)
        if resp.status_code == 400:
            # Content Safety blocked the question before it was queued.
            return self._result("", "blocked", turn_id, "", started)
        resp.raise_for_status()
        task_id = resp.json()["task_id"]

        deadline = started + self._timeout_s
        while time.monotonic() < deadline:
            time.sleep(self._poll_s)
            poll = self._http.get(f"{self._api_url}/a2a/tasks/{task_id}", headers=self._headers())
            poll.raise_for_status()
            body = poll.json()
            if body.get("status") not in PENDING:
                return self._result(
                    str(body.get("content", "")), str(body.get("status")), turn_id, task_id, started
                )
        return self._result("", "timeout", turn_id, task_id, started)

    @staticmethod
    def _result(answer: str, status: str, turn_id: str, task_id: str, started: float) -> dict:
        return {
            "answer": answer,
            "status": status,
            "turn_id": turn_id,
            "task_id": task_id,
            "duration_ms": round((time.monotonic() - started) * 1000),
        }
