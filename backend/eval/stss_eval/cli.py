"""stss-eval: datasets, experiments and online evals on Phoenix.

    stss-eval dataset upload datasets/golden.jsonl --name golden [--append]
    stss-eval dataset from-feedback --name thumbs-down [--days 7] [--rating down]
    stss-eval experiment --dataset golden [--label v1.4] [--gate correctness=0.8] [--no-judge]
    stss-eval annotate [--hours 24] [--limit 100] [--dry-run]

Settings: see settings.py (make eval-* sets them from terraform outputs).
Exit codes: 0 ok, 1 a release gate failed, 2 usage or configuration error.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import datasets, experiment, online, summary
from .agent import AgentClient
from .evaluators import DEFAULT_GATES
from .judge import Judge
from .phoenix_api import Phoenix
from .settings import ConfigError, EvalSettings
from .tokens import TokenProvider

logger = logging.getLogger("stss.eval")


def _gates(values: list[str]) -> dict[str, float]:
    gates = dict(DEFAULT_GATES)
    for value in values:
        name, _, minimum = value.partition("=")
        try:
            gates[name.strip()] = float(minimum)
        except ValueError:
            raise ConfigError(
                f"--gate {value}: expected name=minimum, e.g. correctness=0.8"
            ) from None
    return gates


def _phoenix(s: EvalSettings) -> Phoenix:
    s.require("phoenix_url", "phoenix_api_key")
    return Phoenix(s.phoenix_url, s.phoenix_api_key, s.project)


def _judge(s: EvalSettings, tokens: TokenProvider) -> Judge:
    s.require("apim_base_url")
    return Judge(
        s.apim_base_url,
        s.judge_deployment,
        s.aoai_api_version,
        lambda: tokens.token(s.agent_scope),
    )


def _report(s: EvalSettings, records: list[dict], enabled: bool) -> None:
    if not enabled:
        return
    if not s.app_insights_connection_string:
        logger.warning("APP_INSIGHTS_CONNECTION_STRING not set: no report for the workbook")
        return
    summary.publish(records, s.app_insights_connection_string)
    logger.info("Report: %d record(s) sent to Application Insights", len(records))


def cmd_dataset_upload(args: argparse.Namespace, s: EvalSettings) -> int:
    examples = datasets.load_jsonl(Path(args.path))
    datasets.upload(_phoenix(s), args.name, examples, args.append)
    print(f"Dataset {args.name}: {len(examples)} example(s) uploaded (redacted)")
    return 0


def cmd_dataset_feedback(args: argparse.Namespace, s: EvalSettings) -> int:
    since = datetime.now(UTC) - timedelta(days=args.days)
    count = datasets.upload_feedback(
        _phoenix(s), args.name, since, args.rating, args.limit, args.append
    )
    print(f"Dataset {args.name}: {count} turn(s) rated {args.rating} since {since:%Y-%m-%d}")
    return 0


def cmd_experiment(args: argparse.Namespace, s: EvalSettings) -> int:
    s.require("agent_api_url")
    tokens = TokenProvider()
    phoenix = _phoenix(s)
    agent = AgentClient(s.agent_api_url, lambda: tokens.token(s.agent_scope))
    judge = None if args.no_judge else _judge(s, tokens)
    ran = experiment.run(phoenix, agent, judge, args.dataset, args.label)

    gates = _gates(args.gate)
    stats = summary.summarize(ran)
    failures = summary.check_gates(stats, gates)
    experiment_id = str(ran["experiment_id"])
    url = phoenix.client.experiments.get_experiment_url(str(ran["dataset_id"]), experiment_id)
    print(json.dumps({"experiment_url": url, "summary": stats}, indent=1, default=str))
    _report(
        s,
        summary.experiment_records(
            stats,
            gates,
            dataset=args.dataset,
            experiment_id=experiment_id,
            experiment_url=url,
            label=args.label,
            git_sha=experiment.git_sha(),
        ),
        not args.no_report,
    )
    for failure in failures:
        print(f"GATE FAILED  {failure}", file=sys.stderr)
    return 1 if failures else 0


def cmd_annotate(args: argparse.Namespace, s: EvalSettings) -> int:
    tokens = TokenProvider()
    since = datetime.now(UTC) - timedelta(hours=args.hours)
    stats = online.annotate_recent(_phoenix(s), _judge(s, tokens), since, args.limit, args.dry_run)
    print(json.dumps(stats, indent=1))
    _report(s, summary.online_records(stats, args.hours), not (args.no_report or args.dry_run))
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="stss-eval", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)

    ds = sub.add_parser("dataset", help="Create eval datasets in Phoenix").add_subparsers(
        dest="dataset_command", required=True
    )
    up = ds.add_parser("upload", help="Upload a golden JSONL file")
    up.add_argument("path")
    up.add_argument("--name", required=True)
    up.add_argument("--append", action="store_true", help="Add a version to an existing dataset")
    up.set_defaults(run=cmd_dataset_upload)
    fb = ds.add_parser("from-feedback", help="A dataset of turns users rated (thumbs down)")
    fb.add_argument("--name", required=True)
    fb.add_argument("--days", type=float, default=7)
    fb.add_argument("--rating", choices=["down", "up"], default="down")
    fb.add_argument("--limit", type=int, default=500, help="Root spans to scan, at most")
    fb.add_argument("--append", action="store_true")
    fb.set_defaults(run=cmd_dataset_feedback)

    ex = sub.add_parser("experiment", help="Ask the agents a dataset and evaluate the answers")
    ex.add_argument("--dataset", required=True)
    ex.add_argument("--label", default="", help="Release or change under test (default: git SHA)")
    ex.add_argument("--gate", action="append", default=[], metavar="NAME=MIN")
    ex.add_argument("--no-judge", action="store_true", help="Code evaluators only (no LLM)")
    ex.add_argument(
        "--no-report", action="store_true", help="Do not send the summary to App Insights"
    )
    ex.set_defaults(run=cmd_experiment)

    an = sub.add_parser("annotate", help="LLM-judge recent production turns")
    an.add_argument("--hours", type=float, default=24)
    an.add_argument("--limit", type=int, default=100, help="Turns to judge, at most")
    an.add_argument("--dry-run", action="store_true", help="Judge, but annotate and report nothing")
    an.add_argument("--no-report", action="store_true")
    an.set_defaults(run=cmd_annotate)
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "azure", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    args = parser().parse_args(argv)
    try:
        return args.run(args, EvalSettings.from_env())
    except (datasets.DatasetError, ConfigError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
