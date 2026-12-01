"""Datasets, the agent client, experiments, online evals and the report."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from stss_eval import cli, datasets, experiment, online, summary
from stss_eval.agent import AgentClient
from stss_eval.redaction import redact_value

from tests.eval.conftest import FakeJudge, span

GOLDEN = Path(__file__).resolve().parents[2] / "eval" / "datasets" / "golden.jsonl"


class TestDatasets:
    def test_the_starter_golden_set_is_valid(self) -> None:
        examples = datasets.load_jsonl(GOLDEN)
        assert len(examples) >= 10
        assert {"hr", "general", "research"} <= {r for e in examples for r in e["expected_route"]}

    @pytest.mark.parametrize(
        ("line", "message"),
        [
            ('{"id": "a"}', "required"),
            ('{"id": "a", "question": "q", "colour": "red"}', "unknown fields"),
            ('{"id": "a", "question": "q", "expected_route": ["payroll"]}', "unknown routes"),
            ('{"id": "a", "question": "q", "must_mention": "x"}', "list of strings"),
            ("not json", "not JSON"),
        ],
    )
    def test_invalid_examples(self, tmp_path: Path, line: str, message: str) -> None:
        path = tmp_path / "bad.jsonl"
        path.write_text(line + "\n")
        with pytest.raises(datasets.DatasetError, match=message):
            datasets.load_jsonl(path)

    def test_duplicate_ids(self, tmp_path: Path) -> None:
        path = tmp_path / "dup.jsonl"
        path.write_text('{"id": "a", "question": "q"}\n{"id": "a", "question": "r"}\n')
        with pytest.raises(datasets.DatasetError, match="duplicate"):
            datasets.load_jsonl(path)

    def test_upload_is_redacted(self) -> None:
        data = datasets.to_phoenix(
            [{"id": "x-1", "question": "I am bob@example.com", "reference": "Call 555-123-4567"}]
        )
        assert data["inputs"] == [{"question": "I am [EMAIL]"}]
        assert data["outputs"][0]["reference"] == "Call [PHONE]"
        assert data["metadata"][0]["id"] == "x-1"

    def test_upload_refuses_to_overwrite_without_append(self) -> None:
        class FakeDatasets:
            def __init__(self) -> None:
                self.added: list[str] = []

            def list(self) -> list[dict]:
                return [{"name": "golden"}]

            def add_examples_to_dataset(self, dataset: str, **data: Any) -> None:
                self.added.append(dataset)

        fake = FakeDatasets()
        phoenix = type("P", (), {"client": type("C", (), {"datasets": fake})()})()
        with pytest.raises(datasets.DatasetError, match="--append"):
            datasets.upload(phoenix, "golden", [{"id": "a", "question": "q"}], append=False)
        datasets.upload(phoenix, "golden", [{"id": "a", "question": "q"}], append=True)
        assert fake.added == ["golden"]

    def test_thumbs_down_examples(self) -> None:
        roots = [
            span(
                "supervisor", trace="t1", span_id="a", **{"input.value": "Q1", "output.value": "A1"}
            ),
            span("supervisor", trace="t2", span_id="b", **{"input.value": "Q2"}),
            span("supervisor", trace="t3", span_id="c", **{"input.value": "Q1"}),
        ]
        annotations = [
            {"trace_id": "t1", "result": {"label": "down"}},
            {"trace_id": "t2", "result": {"label": "up"}},
            {"trace_id": "t3", "result": {"label": "down"}},
        ]
        examples = datasets.thumbs_down_examples(roots, annotations)
        # t2 was rated up; t3 asks Q1 again.
        assert [e["question"] for e in examples] == ["Q1"]
        assert examples[0]["rated_answer"] == "A1"
        assert examples[0]["source"] == "feedback:t1"


class TestAgentClient:
    def test_asks_and_polls_until_done(self) -> None:
        requests: list[httpx.Request] = []
        replies = iter(
            [
                httpx.Response(202, json={"task_id": "task-1", "status": "submitted"}),
                httpx.Response(200, json={"task_id": "task-1", "status": "working"}),
                httpx.Response(
                    200, json={"task_id": "task-1", "status": "completed", "content": "20 days"}
                ),
            ]
        )

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return next(replies)

        agent = AgentClient(
            "https://apim.example/supervisor",
            lambda: "user-token",
            poll_s=0,
            http=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        result = agent.ask("How much PTO?")

        assert result["status"] == "completed" and result["answer"] == "20 days"
        post = requests[0]
        assert post.url.path == "/supervisor/a2a/tasks"
        assert post.headers["Authorization"] == "Bearer user-token"
        # Its own turn ID, so the run finds the turn's trace in Phoenix.
        assert result["turn_id"].startswith("eval-")
        assert post.headers["X-Turn-Id"] == result["turn_id"]
        # Not added to the operator's history.
        assert "X-Conversation-Id" not in post.headers
        assert json.loads(post.content)["message"]["content"] == "How much PTO?"
        assert requests[-1].url.path == "/supervisor/a2a/tasks/task-1"

    def test_blocked_question(self) -> None:
        agent = AgentClient(
            "https://apim.example/supervisor",
            lambda: "t",
            http=httpx.Client(
                transport=httpx.MockTransport(lambda r: httpx.Response(400, json={"detail": "x"}))
            ),
        )
        assert agent.ask("bad")["status"] == "blocked"


class TestExperiment:
    def test_turn_facts(self) -> None:
        spans = [
            span("supervisor", **{"stss.eval.root": True, "openinference.span.kind": "AGENT"}),
            span("route", **{"output.value": json.dumps({"targets": ["hr"]})}),
            span(
                "ai_search",
                **{
                    "openinference.span.kind": "TOOL",
                    "tool.name": "ai_search",
                    "output.value": '{"results": ["PTO: 20 days"]}',
                },
            ),
        ]
        facts = experiment.turn_facts(spans)
        assert facts["route"] == ["hr"]
        assert facts["trace_id"] == "t1"
        assert facts["context"].startswith("[ai_search] ")

    def test_general_answer_route(self) -> None:
        assert experiment.turn_facts([span("general")])["route"] == ["general"]

    def test_task_output_is_redacted(self) -> None:
        class Agent:
            def ask(self, question: str) -> dict:
                return {"answer": "Mail hr@example.com", "status": "completed", "turn_id": "eval-1"}

        class Phoenix:
            def turn_spans(self, turn_id: str) -> list:
                return [span("supervisor", trace="abc", **{"stss.eval.root": True})]

            def trace_url(self, trace: str) -> str:
                return f"https://phoenix/redirects/traces/{trace}"

        output = experiment.run_turn(Agent(), Phoenix())({"question": "q"})
        assert output["answer"] == "Mail [EMAIL]"
        assert output["turn_id"] == "eval-1" and output["trace_id"] == "abc"
        assert output["trace_url"].endswith("/abc")


class TestOnline:
    def test_judges_completed_turns_not_yet_annotated(self) -> None:
        class Phoenix:
            def __init__(self) -> None:
                self.annotations: list[tuple[str, str]] = []

            def root_spans(self, since: datetime, limit: int) -> list:
                return [
                    span(
                        "supervisor",
                        trace="t1",
                        span_id="r1",
                        **{"stss.outcome": "completed", "input.value": "Q"},
                    ),
                    span("supervisor", trace="t2", span_id="r2", **{"stss.outcome": "completed"}),
                    span("supervisor", trace="t3", span_id="r3", **{"stss.outcome": "error"}),
                ]

            def annotated_span_ids(self, span_ids: list, name: str) -> set:
                return {"r2"}

            def trace_spans(self, trace_ids: list) -> list:
                assert trace_ids == ["t1"]
                return [
                    span(
                        "ai_search",
                        trace="t1",
                        **{"openinference.span.kind": "TOOL", "output.value": "ctx"},
                    )
                ]

            def annotate_span(self, span_id: str, name: str, result: dict) -> None:
                self.annotations.append((span_id, name))

        phoenix, judge = Phoenix(), FakeJudge(score=0.5)
        stats = online.annotate_recent(phoenix, judge, datetime.now(UTC), limit=10)

        assert sorted(phoenix.annotations) == [("r1", "groundedness"), ("r1", "helpfulness")]
        assert stats == {
            "groundedness": {"count": 1, "mean_score": 0.5},
            "helpfulness": {"count": 1, "mean_score": 0.5},
        }


class TestSummary:
    RAN = {
        "evaluation_runs": [
            {"name": "answered", "result": {"score": 1.0}},
            {"name": "answered", "result": {"score": 0.0}},
            {"name": "route_match", "result": {"label": "not_applicable"}},
            {"name": "correctness", "result": {"score": 0.5}},
            {"name": "correctness", "error": "judge failed"},
        ]
    }

    def test_summarize(self) -> None:
        stats = summary.summarize(self.RAN)
        assert stats["answered"] == {
            "examples": 2,
            "scored": 2,
            "errors": 0,
            "mean_score": 0.5,
            "pass_rate": 0.5,
        }
        assert stats["route_match"]["mean_score"] is None
        assert stats["correctness"]["errors"] == 1

    def test_gates(self) -> None:
        stats = summary.summarize(self.RAN)
        failures = summary.check_gates(
            stats, {"answered": 0.9, "route_match": 0.9, "correctness": 0.4}
        )
        assert failures == [
            "answered: mean 0.50 < gate 0.90",
            "correctness: 1 evaluation error(s)",
        ]

    def test_records_carry_scores_not_text(self) -> None:
        records = summary.experiment_records(
            summary.summarize(self.RAN),
            {"answered": 0.9},
            dataset="golden",
            experiment_id="e1",
            experiment_url="https://phoenix/e1",
            label="v1",
            git_sha="abc123",
        )
        answered = next(r for r in records if r["evaluator"] == "answered")
        assert answered["event_category"] == "eval" and answered["event_type"] == "eval_score"
        assert answered["gate_passed"] is False
        assert (
            summary.online_records({"helpfulness": {"count": 3, "mean_score": 0.8}}, 24)[0][
                "window_hours"
            ]
            == 24
        )

    def test_publish_signs_in_with_entra(self) -> None:
        """App Insights has local auth disabled: the exporter gets a credential."""
        from unittest.mock import patch

        cs = "InstrumentationKey=abc;IngestionEndpoint=https://example.com/"
        cred = object()
        with patch("azure.monitor.opentelemetry.exporter.AzureMonitorLogExporter") as exporter:
            summary.publish(
                summary.online_records({"helpfulness": {"count": 3, "mean_score": 0.8}}, 24),
                cs,
                credential=cred,
            )
        exporter.from_connection_string.assert_called_once_with(cs, credential=cred)


class TestCli:
    def test_redaction_keeps_ids(self) -> None:
        value = redact_value({"turn_id": "4111111111111111", "answer": "4111 1111 1111 1111"})
        assert value == {"turn_id": "4111111111111111", "answer": "[CARD]"}

    def test_missing_settings_exit_2(self, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        for name in ("PHOENIX_URL", "PHOENIX_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        assert cli.main(["dataset", "upload", str(GOLDEN), "--name", "golden"]) == 2
        assert "PHOENIX_URL" in capsys.readouterr().err

    def test_gates_parse(self) -> None:
        gates = cli._gates(["correctness=0.8", "custom=0.5"])
        assert gates["correctness"] == 0.8 and gates["custom"] == 0.5
        assert gates["answered"] == 0.95
        with pytest.raises(cli.ConfigError):
            cli._gates(["correctness"])


def test_judge_runs_on_the_eval_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The judge's default is the eval platform's deployment, which the kill switch knows."""
    from stss_eval.settings import EvalSettings
    from stss_kill_switch.manifest import load_manifest

    monkeypatch.delenv("JUDGE_DEPLOYMENT", raising=False)
    monkeypatch.setenv("AOAI_CHAT_DEPLOYMENT", "gpt-5-mini")
    judge = EvalSettings.from_env().judge_deployment
    assert judge == "gpt-5-mini-eval"
    entry = next(m for m in load_manifest().models if m.model_id == judge)
    assert "apim.aoai" in entry.enforced_at
