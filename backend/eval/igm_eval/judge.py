"""LLM-as-judge through APIM /openai (the same governed path as the agents).

The judge only ever sees redacted text (the traces and datasets are), and
its explanations are redacted again before they reach Phoenix.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import httpx

from .redaction import redact_text

_SYSTEM = (
    "You are a strict evaluator of an enterprise assistant's answers. Personal data "
    "in the texts is masked as [EMAIL], [PHONE], [SSN], [CARD], [JWT]: treat a masked "
    "value as present and correct, never as an error. Reply with JSON only: "
    '{"label": "<one of the labels>", "score": <0.0-1.0>, "explanation": "<one or two sentences>"}.'
)

RUBRICS: dict[str, dict[str, Any]] = {
    "correctness": {
        "labels": ["correct", "partially_correct", "incorrect"],
        "instructions": (
            "Compare the ANSWER with the REFERENCE answer for the QUESTION. correct: it "
            "states the reference's key facts and nothing contradicting them; "
            "partially_correct: some key facts missing or vague; incorrect: wrong, "
            "contradicting, or a refusal although the reference answers it."
        ),
        "fields": ("question", "reference", "answer"),
    },
    "groundedness": {
        "labels": ["grounded", "partially_grounded", "ungrounded"],
        "instructions": (
            "Is every factual claim in the ANSWER supported by the CONTEXT the assistant "
            "retrieved? grounded: all claims supported, or the answer says the context "
            "does not cover it; partially_grounded: some claims unsupported; "
            "ungrounded: the main claims are not in the context."
        ),
        "fields": ("question", "context", "answer"),
    },
    "helpfulness": {
        "labels": ["helpful", "somewhat_helpful", "unhelpful"],
        "instructions": (
            "Does the ANSWER address the QUESTION directly, clearly and completely, as a "
            "user at this company would want? A justified 'I don't have access' or "
            "'I can't find that' is somewhat_helpful; an error message or an off-topic "
            "answer is unhelpful."
        ),
        "fields": ("question", "answer"),
    },
}

_SCORES = {0: 1.0, 1: 0.5, 2: 0.0}


def parse(content: str, labels: list[str]) -> dict[str, Any]:
    """The judge's JSON reply as {label, score, explanation}; unknown labels fail loudly."""
    match = re.search(r"\{.*\}", content or "", re.DOTALL)
    if not match:
        raise ValueError(f"Judge reply is not JSON: {content[:200]!r}")
    data = json.loads(match.group(0))
    label = str(data.get("label", "")).strip().lower()
    if label not in labels:
        raise ValueError(f"Judge label {label!r} not in {labels}")
    return {
        "label": label,
        # The score follows the label, so it is comparable across runs.
        "score": _SCORES[labels.index(label)],
        "explanation": redact_text(str(data.get("explanation", ""))),
    }


class Judge:
    def __init__(
        self,
        apim_base_url: str,
        deployment: str,
        api_version: str,
        token: Callable[[], str],
        http: httpx.Client | None = None,
    ) -> None:
        self._url = (
            f"{apim_base_url.rstrip('/')}/openai/deployments/{deployment}"
            f"/chat/completions?api-version={api_version}"
        )
        self._token = token
        self._http = http or httpx.Client(timeout=120)

    def grade(self, rubric: str, **texts: str) -> dict[str, Any]:
        spec = RUBRICS[rubric]
        body = "\n\n".join(
            f"{field.upper()}:\n{redact_text(str(texts.get(field) or '(none)'))}"
            for field in spec["fields"]
        )
        labels = ", ".join(spec["labels"])
        messages = [
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": f"{spec['instructions']}\nLabels: {labels}.\n\n{body}"},
        ]
        # No temperature/max_tokens: GPT-5-family models reject them (see the supervisor).
        resp = self._http.post(
            self._url,
            json={"messages": messages, "response_format": {"type": "json_object"}},
            headers={"Authorization": f"Bearer {self._token()}"},
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        return parse(content, spec["labels"])
