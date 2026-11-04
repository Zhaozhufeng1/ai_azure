"""The envelope's columns are defined in four places; keep them identical.

infra/modules/audit_envelope/kql/turn_envelopes.kql (final project) + the curator's columns
  == infra/modules/audit_envelope local.envelope_columns (table and ingestion stream, in order)
  == schema/envelope.schema.json properties
and the curator's list columns are the table's dynamic ones.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import curator

# backend/audit_envelope (the component) and its Terraform module.
ROOT = Path(__file__).resolve().parents[2] / "audit_envelope"
MODULE = ROOT.parents[1] / "infra" / "modules" / "audit_envelope"
CURATOR_COLUMNS = ["CuratedAt", "CuratorVersion", "TruncatedColumns"]


def kql_columns() -> list[str]:
    text = (MODULE / "kql" / "turn_envelopes.kql").read_text()
    final = text.rsplit("| project\n", 1)[1]
    return [re.match(r"\s*(\w+)", line).group(1) for line in final.splitlines() if line.strip()]


def terraform_columns() -> list[tuple[str, str]]:
    text = (MODULE / "main.tf").read_text()
    return re.findall(r'\{ name = "(\w+)", type = "(\w+)"', text)


def test_kql_and_curator_produce_the_table_columns_in_order() -> None:
    assert kql_columns() + CURATOR_COLUMNS == [name for name, _ in terraform_columns()]


def test_schema_documents_every_column() -> None:
    schema = json.loads((ROOT / "schema" / "envelope.schema.json").read_text())
    assert list(schema["properties"]) == [name for name, _ in terraform_columns()]


def test_curator_list_columns_are_the_dynamic_columns() -> None:
    dynamic = {name for name, kind in terraform_columns() if kind == "dynamic"}
    assert set(curator.LIST_COLUMNS) == dynamic - {"TruncatedColumns"}
