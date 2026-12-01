"""Outbound check before a query leaves the tenant (plan layer L4).

The safety net behind the label rule and the generic rewrites: anything
mislabelled is still stopped here. Run by the MCP server on every web_search
query (the only call that leaves the tenant, to Bing) before it is sent.

Blocks a query that contains:
  - a restricted term: project codenames and similar, a JSON list of strings
    in the Key Vault secret OUTBOUND_TERMS_SECRET (owned by HR, never in git
    or Terraform state; set with `az keyvault secret set`). Whole words, any
    case. No secret configured = no term list.
  - personal data: an email address, a phone number, a US social security
    number, an IBAN.
  - a money amount of 1,000 or more ($85,000, EUR 120000, 95k USD): salaries
    and internal figures.

Blocked -> the query is not sent, a security event `outbound_blocked` is
logged (no query text: it may hold the very data being stopped), and the
caller gets a generic message. No user override (decision P5).

The term list is cached for TERMS_TTL_SECONDS. If the vault is configured but
cannot be read and nothing is cached, every query is blocked (fail closed); a
missing secret (404) is an empty list.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass

import httpx
from stss_shared.config import get_settings

from . import key_vault

logger = logging.getLogger(__name__)

TERMS_TTL_SECONDS = 300

BLOCKED_MESSAGE = (
    "The research assistant couldn't search for this. Try rephrasing without internal details."
)

_PATTERNS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "phone": re.compile(
        r"(?<![\w+])\+\d{1,3}[\s.-]?\(?\d{1,4}\)?(?:[\s.-]?\d{2,4}){2,4}(?!\w)"
        r"|\(\d{3}\)\s?\d{3}-\d{4}\b"
        r"|\b\d{3}[-.]\d{3}[-.]\d{4}\b"
    ),
    "ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    "iban": re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,3})?\b"),
    "money": re.compile(
        # $85,000 / € 120.000 / £1200 / $95k
        r"[$€£]\s?\d{1,3}(?:[,.\s]\d{3})+(?!\d)"
        r"|[$€£]\s?\d{4,}"
        r"|[$€£]\s?\d+(?:[.,]\d+)?\s?[kKmM]\b"
        # 120000 EUR / 85,000 USD / 95k USD
        r"|\b\d{1,3}(?:[,.\s]\d{3})+\s?(?:USD|EUR|GBP|CHF|dollars|euros|pounds)\b"
        r"|\b\d{4,}\s?(?:USD|EUR|GBP|CHF|dollars|euros|pounds)\b"
        r"|\b\d+(?:[.,]\d+)?\s?[kK]\s?(?:USD|EUR|GBP|CHF)\b",
        re.IGNORECASE,
    ),
}


@dataclass
class Verdict:
    allowed: bool
    rule: str = ""  # which check blocked it: "term", "email", "money", ...


class OutboundCheckUnavailable(Exception):
    """The restricted-term list could not be read (and none is cached)."""


_terms: tuple[float, list[str]] | None = None


def reset_cache() -> None:
    """Forget the cached term list (tests)."""
    global _terms
    _terms = None


async def _fetch_terms() -> list[str]:
    s = get_settings()
    if not (s.key_vault_url and s.outbound_terms_secret):
        return []
    url = key_vault._secret_url(s.key_vault_url.rstrip("/"), s.outbound_terms_secret)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(url, headers=await key_vault._headers())
    except Exception as exc:  # noqa: BLE001
        raise OutboundCheckUnavailable(f"term list unreadable: {exc}") from exc
    if resp.status_code == 404:
        logger.warning("Restricted-term secret %s does not exist", s.outbound_terms_secret)
        return []
    if resp.status_code != 200:
        raise OutboundCheckUnavailable(f"term list unreadable ({resp.status_code})")
    raw = str(resp.json().get("value", "") or "")
    try:
        terms = json.loads(raw) if raw.strip() else []
    except json.JSONDecodeError as exc:
        raise OutboundCheckUnavailable("term list is not a JSON list") from exc
    if not isinstance(terms, list):
        raise OutboundCheckUnavailable("term list is not a JSON list")
    return [str(t).strip() for t in terms if str(t).strip()]


async def restricted_terms() -> list[str]:
    global _terms
    now = time.monotonic()
    if _terms and now - _terms[0] < TERMS_TTL_SECONDS:
        return _terms[1]
    try:
        terms = await _fetch_terms()
    except OutboundCheckUnavailable:
        if _terms:  # keep the last good list rather than open or close
            logger.warning("Restricted-term list unreadable; using the cached one")
            return _terms[1]
        raise
    _terms = (now, terms)
    return terms


def _has_term(text: str, term: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text, re.IGNORECASE) is not None


async def check(query: str) -> Verdict:
    """May `query` leave the tenant?"""
    try:
        terms = await restricted_terms()
    except OutboundCheckUnavailable as exc:
        logger.error("Outbound check unavailable, blocking: %s", exc)
        return Verdict(False, "unavailable")
    if any(_has_term(query, t) for t in terms):
        return Verdict(False, "term")
    for rule, pattern in _PATTERNS.items():
        if pattern.search(query):
            return Verdict(False, rule)
    return Verdict(True)
