"""Eval datasets in Phoenix: from a golden JSONL file, or from thumbs-down turns.

Golden file (backend/eval/datasets/*.jsonl), one example per line:

    {"id": "hr-pto-1", "question": "How many PTO days do I get?",
     "expected_route": ["hr"], "reference": "25 days a year ...",
     "must_mention": ["25"], "must_not_mention": [], "tags": ["hr"]}

Only `id` and `question` are required. Phoenix stores the question as the
example's input, the rest as its expected output, id/tags as metadata.
Every text is redacted before upload.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from .phoenix_api import Phoenix, attr, span_id, trace_id
from .redaction import redact_value

_LISTS = ("expected_route", "must_mention", "must_not_mention", "tags")
_KNOWN = {"id", "question", "reference", *_LISTS}
ROUTES = {"general", "hr", "research"}


class DatasetError(ValueError):
    pass


def validate(example: dict[str, Any], where: str) -> dict[str, Any]:
    unknown = set(example) - _KNOWN
    if unknown:
        raise DatasetError(f"{where}: unknown fields {sorted(unknown)}")
    if not str(example.get("id") or "").strip() or not str(example.get("question") or "").strip():
        raise DatasetError(f"{where}: id and question are required")
    for key in _LISTS:
        value = example.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise DatasetError(f"{where}: {key} must be a list of strings")
    bad_routes = set(example.get("expected_route", [])) - ROUTES
    if bad_routes:
        raise DatasetError(f"{where}: unknown routes {sorted(bad_routes)} (use {sorted(ROUTES)})")
    return example


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    examples: list[dict[str, Any]] = []
    seen: set[str] = set()
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("//"):
            continue
        where = f"{path.name}:{number}"
        try:
            example = json.loads(line)
        except ValueError as exc:
            raise DatasetError(f"{where}: not JSON ({exc})") from exc
        validate(example, where)
        if example["id"] in seen:
            raise DatasetError(f"{where}: duplicate id {example['id']}")
        seen.add(example["id"])
        examples.append(example)
    if not examples:
        raise DatasetError(f"{path}: no examples")
    return examples


def to_phoenix(examples: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Redacted inputs, outputs and metadata for create_dataset."""
    inputs, outputs, metadata = [], [], []
    for e in examples:
        inputs.append(redact_value({"question": e["question"]}))
        outputs.append(
            redact_value(
                {
                    "reference": e.get("reference", ""),
                    "expected_route": e.get("expected_route", []),
                    "must_mention": e.get("must_mention", []),
                    "must_not_mention": e.get("must_not_mention", []),
                }
            )
        )
        metadata.append(
            {"id": e["id"], "tags": e.get("tags", []), "source": e.get("source", "golden")}
        )
    return {"inputs": inputs, "outputs": outputs, "metadata": metadata}


def upload(phoenix: Phoenix, name: str, examples: list[dict[str, Any]], append: bool) -> Any:
    """Create dataset `name` (or add a version to it with `append`)."""
    data = to_phoenix(examples)
    datasets = phoenix.client.datasets
    existing = {d.get("name") for d in datasets.list()}
    if name in existing:
        if not append:
            raise DatasetError(f"Dataset {name} exists: pass --append to add a version")
        return datasets.add_examples_to_dataset(dataset=name, **data)
    return datasets.create_dataset(
        name=name, dataset_description="STSS agent evals (redacted)", **data
    )


def thumbs_down_examples(
    roots: list[dict[str, Any]], annotations: list[dict[str, Any]], rating: str = "down"
) -> list[dict[str, Any]]:
    """Examples from rated turns: the question, and the rated answer as metadata.

    Reviewers then add a reference answer in the Phoenix UI. Questions asked
    several times appear once.
    """
    rated = {
        str(a.get("trace_id"))
        for a in annotations
        if str((a.get("result") or {}).get("label", "")) == rating
    }
    examples: list[dict[str, Any]] = []
    questions: set[str] = set()
    for root in roots:
        question = str(attr(root, "input.value") or "").strip()
        if trace_id(root) not in rated or not question or question in questions:
            continue
        questions.add(question)
        examples.append(
            {
                "id": f"feedback-{span_id(root)}",
                "question": question,
                "tags": [f"feedback:{rating}"],
                "source": f"feedback:{trace_id(root)}",
                "rated_answer": str(attr(root, "output.value") or ""),
            }
        )
    return examples


def upload_feedback(
    phoenix: Phoenix, name: str, since: datetime, rating: str, limit: int, append: bool
) -> int:
    """Dataset `name` from the turns rated `rating` since `since`. Returns the example count."""
    roots = phoenix.root_spans(since, limit)
    annotations = phoenix.trace_annotations({trace_id(r) for r in roots}, "user_feedback")
    examples = thumbs_down_examples(roots, annotations, rating)
    if not examples:
        return 0
    data = to_phoenix(examples)
    for meta, example in zip(data["metadata"], examples, strict=True):
        meta["rated_answer"] = redact_value(example["rated_answer"])
        meta["trace_url"] = phoenix.trace_url(example["source"].split(":", 1)[1])
    datasets = phoenix.client.datasets
    if name in {d.get("name") for d in datasets.list()}:
        if not append:
            raise DatasetError(f"Dataset {name} exists: pass --append to add a version")
        datasets.add_examples_to_dataset(dataset=name, **data)
    else:
        datasets.create_dataset(
            name=name, dataset_description=f"Turns rated {rating} (redacted)", **data
        )
    return len(examples)
