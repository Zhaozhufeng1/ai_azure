"""Experiment evaluators and the LLM judge."""

from __future__ import annotations

import json

import httpx
import pytest
from stss_eval import evaluators as ev
from stss_eval.judge import Judge, parse
from stss_shared.task_intake import GENERIC_FAILURE

from tests.eval.conftest import FakeJudge

DONE = {"status": "completed", "answer": "You get 20 days of PTO.", "route": ["hr"]}


class TestCodeEvaluators:
    def test_answered(self) -> None:
        assert ev.answered(DONE)["score"] == 1.0
        assert ev.answered({**DONE, "status": "failed"})["score"] == 0.0
        assert ev.answered({**DONE, "answer": "  "})["score"] == 0.0
        assert ev.answered({**DONE, "answer": GENERIC_FAILURE})["score"] == 0.0

    def test_route_match_ignores_order(self) -> None:
        output = {**DONE, "route": ["research", "hr"]}
        assert ev.route_match(output, {"expected_route": ["hr", "research"]})["score"] == 1.0
        assert ev.route_match(DONE, {"expected_route": ["general"]})["score"] == 0.0

    def test_not_applicable_without_expectations(self) -> None:
        for evaluator in (ev.route_match, ev.mentions, ev.avoids):
            result = evaluator(DONE, {})
            assert result == ev.NOT_APPLICABLE and "score" not in result

    def test_mentions_is_a_share(self) -> None:
        result = ev.mentions(DONE, {"must_mention": ["20", "manager"]})
        assert result["score"] == 0.5 and result["label"] == "fail"
        assert ev.mentions(DONE, {"must_mention": ["pto"]})["label"] == "pass"

    def test_avoids(self) -> None:
        assert ev.avoids(DONE, {"must_not_mention": ["150,000"]})["score"] == 1.0
        assert ev.avoids(DONE, {"must_not_mention": ["20 DAYS"]})["score"] == 0.0


class TestJudgedEvaluators:
    def _by_name(self, judge: FakeJudge) -> dict:
        return {f.__name__: f for f in ev.judges(judge)}

    def test_correctness_needs_a_reference(self) -> None:
        judge = FakeJudge()
        correctness = self._by_name(judge)["correctness"]
        assert correctness({"question": "q"}, DONE, {}) == ev.NOT_APPLICABLE
        assert correctness({"question": "q"}, DONE, {"reference": "20 days"})["score"] == 1.0
        assert judge.calls[0][0] == "correctness"
        assert judge.calls[0][1]["reference"] == "20 days"

    def test_groundedness_needs_context(self) -> None:
        groundedness = self._by_name(FakeJudge())["groundedness"]
        assert groundedness({"question": "q"}, DONE) == ev.NOT_APPLICABLE
        assert groundedness({"question": "q"}, {**DONE, "context": "PTO: 20 days"})["score"] == 1.0

    def test_failed_turns_are_not_judged(self) -> None:
        judge = FakeJudge()
        for f in ev.judges(judge):
            names = f.__code__.co_varnames[: f.__code__.co_argcount]
            kwargs = {"input": {"question": "q"}, "output": {"status": "failed"}}
            if "expected" in names:
                kwargs["expected"] = {"reference": "r"}
            assert f(**kwargs) == ev.NOT_APPLICABLE
        assert judge.calls == []


class TestJudge:
    LABELS = ["correct", "partially_correct", "incorrect"]

    def test_parse_scores_follow_the_label(self) -> None:
        result = parse(
            '{"label": "Partially_Correct", "score": 0.9, "explanation": "x"}', self.LABELS
        )
        assert result["label"] == "partially_correct" and result["score"] == 0.5

    def test_parse_rejects_unknown_labels_and_non_json(self) -> None:
        with pytest.raises(ValueError):
            parse('{"label": "great"}', self.LABELS)
        with pytest.raises(ValueError):
            parse("no json here", self.LABELS)

    def test_parse_redacts_the_explanation(self) -> None:
        result = parse('{"label": "correct", "explanation": "mail bob@example.com"}', self.LABELS)
        assert result["explanation"] == "mail [EMAIL]"

    def test_grade_sends_redacted_text_through_apim(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            content = json.dumps({"label": "helpful", "explanation": "fine"})
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

        judge = Judge(
            "https://apim.example",
            "gpt-5-mini",
            "2024-06-01",
            lambda: "token-1",
            http=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        result = judge.grade("helpfulness", question="I am bob@example.com", answer="Hello")

        assert result == {"label": "helpful", "score": 1.0, "explanation": "fine"}
        request = seen[0]
        assert str(request.url).startswith(
            "https://apim.example/openai/deployments/gpt-5-mini/chat/completions"
        )
        assert request.headers["Authorization"] == "Bearer token-1"
        body = json.loads(request.content)
        assert "bob@example.com" not in json.dumps(body)
        assert "temperature" not in body
