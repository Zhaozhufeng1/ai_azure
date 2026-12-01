"""Experiment summaries, release gates, and the stakeholder report.

The report is a handful of AppTraces records per run (event_category
"eval"), which the workbook "STSS agent evals" (infra/modules/phoenix) charts
over time. They carry scores and links, never prompts or answers:

    event_type eval_score   one per evaluator of an experiment: dataset,
                            experiment, label, git_sha, evaluator, examples,
                            scored, mean_score, pass_rate, gate, gate_passed,
                            experiment_url
    event_type online_eval  one per evaluator of an online run: evaluator,
                            count, mean_score, window_hours
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any

logger = logging.getLogger("stss.eval")


def _get(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def summarize(ran: Any) -> dict[str, dict[str, Any]]:
    """{evaluator: {examples, scored, errors, mean_score, pass_rate}} of a RanExperiment."""
    scores: dict[str, list[float]] = defaultdict(list)
    seen: dict[str, int] = defaultdict(int)
    errors: dict[str, int] = defaultdict(int)
    for run in _get(ran, "evaluation_runs") or []:
        name = str(_get(run, "name"))
        seen[name] += 1
        if _get(run, "error"):
            errors[name] += 1
            continue
        score = _get(_get(run, "result") or {}, "score")
        if score is not None:
            scores[name].append(float(score))
    summary: dict[str, dict[str, Any]] = {}
    for name in seen:
        values = scores[name]
        summary[name] = {
            "examples": seen[name],
            "scored": len(values),
            "errors": errors[name],
            "mean_score": sum(values) / len(values) if values else None,
            "pass_rate": sum(1 for v in values if v >= 1.0) / len(values) if values else None,
        }
    return summary


def check_gates(summary: dict[str, dict[str, Any]], gates: dict[str, float]) -> list[str]:
    """The gate failures (empty when the release may go). Unscored evaluators are skipped."""
    failures = []
    for name, minimum in sorted(gates.items()):
        stats = summary.get(name)
        if not stats or stats["mean_score"] is None:
            continue
        if stats["errors"]:
            failures.append(f"{name}: {stats['errors']} evaluation error(s)")
        if stats["mean_score"] < minimum:
            failures.append(f"{name}: mean {stats['mean_score']:.2f} < gate {minimum:.2f}")
    return failures


def experiment_records(
    summary: dict[str, dict[str, Any]],
    gates: dict[str, float],
    *,
    dataset: str,
    experiment_id: str,
    experiment_url: str,
    label: str,
    git_sha: str,
) -> list[dict[str, Any]]:
    records = []
    for name, stats in sorted(summary.items()):
        gate = gates.get(name)
        mean = stats["mean_score"]
        records.append(
            {
                "event_category": "eval",
                "event_type": "eval_score",
                "dataset": dataset,
                "experiment_id": experiment_id,
                "experiment_url": experiment_url,
                "label": label,
                "git_sha": git_sha,
                "evaluator": name,
                "examples": stats["examples"],
                "scored": stats["scored"],
                "mean_score": mean,
                "pass_rate": stats["pass_rate"],
                "gate": gate,
                "gate_passed": None if gate is None or mean is None else mean >= gate,
            }
        )
    return records


def online_records(stats: dict[str, dict[str, float]], window_hours: float) -> list[dict[str, Any]]:
    return [
        {
            "event_category": "eval",
            "event_type": "online_eval",
            "evaluator": name,
            "count": s["count"],
            "mean_score": s["mean_score"],
            "window_hours": window_hours,
        }
        for name, s in sorted(stats.items())
    ]


def publish(records: list[dict[str, Any]], connection_string: str, credential: Any = None) -> None:
    """Send the records to Application Insights (AppTraces, AppRoleName stss-pilot.eval-runner).

    App Insights accepts Entra-authenticated telemetry only: the exporter signs
    in with `credential`, default DefaultAzureCredential (your `az login`),
    which needs Monitoring Metrics Publisher on App Insights (infra/access gives
    it to operators). The connection string only gives the endpoint.
    """
    if not records:
        return
    from azure.monitor.opentelemetry.exporter import AzureMonitorLogExporter
    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.resources import Resource

    if credential is None:
        from azure.identity import DefaultAzureCredential

        credential = DefaultAzureCredential()
    provider = LoggerProvider(
        resource=Resource({"service.name": "eval-runner", "service.namespace": "stss-pilot"})
    )
    provider.add_log_record_processor(
        BatchLogRecordProcessor(
            AzureMonitorLogExporter.from_connection_string(connection_string, credential=credential)
        )
    )
    handler = LoggingHandler(level=logging.INFO, logger_provider=provider)
    report = logging.getLogger("stss.eval.report")
    report.propagate = False
    report.setLevel(logging.INFO)
    report.addHandler(handler)
    try:
        for record in records:
            fields = {k: ("" if v is None else str(v)) for k, v in record.items()}
            report.info(
                "Eval %s %s: %s",
                record["event_type"],
                record["evaluator"],
                record["mean_score"],
                extra=fields,
            )
        provider.force_flush()
    finally:
        report.removeHandler(handler)
        provider.shutdown()
