"""Ingestion: manifest group names -> Entra group object IDs.

Tokens carry group object IDs, so ACLs must store IDs: a name left in an ACL
matches no user. Ingestion therefore fails on unmapped names by default.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "ingest_local", Path(__file__).resolve().parents[1] / "ingestion_local" / "ingest_local.py"
)
assert _SPEC and _SPEC.loader
ingest = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ingest)

MAPPING = {"hr-admins": "11111111-aaaa", "people-managers": "22222222-bbbb"}


class TestResolveGroupIds:
    def test_names_map_to_object_ids(self) -> None:
        assert ingest.resolve_group_ids(["people-managers", "hr-admins"], MAPPING) == [
            "22222222-bbbb",
            "11111111-aaaa",
        ]

    def test_public_is_kept(self) -> None:
        assert ingest.resolve_group_ids(["public"], {}) == ["public"]

    def test_unmapped_name_fails(self) -> None:
        with pytest.raises(ingest.GroupMappingError, match="finance"):
            ingest.resolve_group_ids(["finance"], MAPPING)

    def test_unmapped_name_kept_when_allowed(self) -> None:
        assert ingest.resolve_group_ids(["finance"], MAPPING, allow_unmapped=True) == ["finance"]


class TestDocumentGroupIds:
    def test_reads_json_map(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DOCUMENT_GROUP_IDS", json.dumps(MAPPING))
        assert ingest.document_group_ids() == MAPPING

    def test_unset_is_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("DOCUMENT_GROUP_IDS", raising=False)
        assert ingest.document_group_ids() == {}

    def test_rejects_non_map(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DOCUMENT_GROUP_IDS", '["11111111-aaaa"]')
        with pytest.raises(ingest.GroupMappingError):
            ingest.document_group_ids()


class TestLoadManifest:
    def test_sample_manifest_resolves(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Every group in the shipped manifest is a Terraform document group."""
        monkeypatch.setenv("DOCUMENT_GROUP_IDS", json.dumps(MAPPING))
        manifest = ingest.load_manifest()
        acls = {entry["id"]: entry["group_ids"] for entry in manifest}
        assert acls["hr-leave-policy-001"] == ["public"]
        assert acls["hr-comp-bands-001"] == ["11111111-aaaa"]
        assert acls["hr-term-process-001"] == ["22222222-bbbb", "11111111-aaaa"]

    def test_exits_without_mapping(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("DOCUMENT_GROUP_IDS", raising=False)
        with pytest.raises(SystemExit) as exc:
            ingest.load_manifest()
        assert exc.value.code == 1


class TestDocIndex:
    """Documents index only: memory indexes are the memory job's (test_memory_job.py)."""

    def test_valid_name(self) -> None:
        assert ingest.doc_index_name(" hr-docs-v2 ") == "hr-docs-v2"

    @pytest.mark.parametrize("name", ["Bad", "a_b", "-a", "a-", "a--b", "x" * 129, ""])
    def test_invalid_name_fails_before_any_request(self, name: str) -> None:
        with pytest.raises(ingest.IndexNameError, match="Invalid index name"):
            ingest.doc_index_name(name)

    def test_each_index_has_its_own_copy(self) -> None:
        a = ingest.index_schema("docs-a")
        b = ingest.index_schema("docs-b")
        assert (a["name"], b["name"]) == ("docs-a", "docs-b")
        assert a["fields"] == b["fields"]
        a["fields"].append({"name": "extra"})
        assert a["fields"] != b["fields"]  # nothing shared

    def test_no_memory_index_in_ingestion(self) -> None:
        assert not (ingest.HERE / "memory_index_schema.json").exists()
