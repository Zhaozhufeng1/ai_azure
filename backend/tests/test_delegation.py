"""Tests for the delegation policy (delegation.py)."""

from __future__ import annotations

import os

import pytest
from stss_shared.delegation import DelegationDenied, authorize_delegation


@pytest.fixture(autouse=True)
def _env(clean_env: None) -> None:  # noqa: ARG001
    from stss_shared.config import get_settings

    get_settings.cache_clear()


def _set_policy(value: str) -> None:
    from stss_shared.config import get_settings

    os.environ["DELEGATION_POLICY"] = value
    get_settings.cache_clear()


class TestAuthorizeDelegation:
    def test_default_policy_allows_known_specialists(self) -> None:
        authorize_delegation("hr", [])
        authorize_delegation("research", ["any"])

    def test_unknown_target_denied(self) -> None:
        with pytest.raises(DelegationDenied, match="not allowed"):
            authorize_delegation("finance", ["HR"])

    def test_group_restricted_target_allows_member(self) -> None:
        _set_policy('{"hr": ["hr-group"], "research": []}')
        authorize_delegation("hr", ["other", "hr-group"])

    def test_group_restricted_target_denies_non_member(self) -> None:
        _set_policy('{"hr": ["hr-group"], "research": []}')
        with pytest.raises(DelegationDenied, match="not in a group"):
            authorize_delegation("hr", ["other"])

    def test_invalid_policy_denies(self) -> None:
        _set_policy("not json")
        with pytest.raises(DelegationDenied, match="Invalid DELEGATION_POLICY"):
            authorize_delegation("hr", [])

    def test_non_object_policy_denies(self) -> None:
        _set_policy('["hr"]')
        with pytest.raises(DelegationDenied, match="expected a JSON object"):
            authorize_delegation("hr", [])
