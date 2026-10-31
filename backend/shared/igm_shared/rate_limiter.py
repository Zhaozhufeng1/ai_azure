"""App-level rate limiter for agents and MCP server.

Since APIM Consumption SKU does not support the `rate-limit-by-key` policy,
we implement a simple in-memory token-bucket rate limiter per caller identity.

In production with multiple replicas, this should be replaced with a
distributed rate limiter (e.g. Redis-based). For the pilot, in-memory is
sufficient since ACA single-replica mode is used.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict

from fastapi import HTTPException, Request

from .config import get_settings
from .telemetry import client_ip_of, security_event


class TokenBucket:
    """Simple token-bucket rate limiter."""

    def __init__(self, rate: int, burst: int) -> None:
        self._rate = rate  # tokens per minute
        self._burst = burst  # max burst size
        self._tokens: dict[str, float] = defaultdict(lambda: float(burst))
        self._last_refill: dict[str, float] = defaultdict(time.monotonic)

    def consume(self, key: str, tokens: int = 1) -> bool:
        now = time.monotonic()
        # Initialize if first time seeing this key
        if key not in self._tokens:
            self._tokens[key] = float(self._burst)
            self._last_refill[key] = now
            if self._tokens[key] >= tokens:
                self._tokens[key] -= tokens
                return True
            return False

        # Refill tokens based on elapsed time
        elapsed = now - self._last_refill[key]
        self._tokens[key] = min(
            self._burst,
            self._tokens[key] + elapsed * (self._rate / 60.0),
        )
        self._last_refill[key] = now

        if self._tokens[key] >= tokens:
            self._tokens[key] -= tokens
            return True
        return False


# Global rate limiter instance
_bucket: TokenBucket | None = None


def get_rate_limiter() -> TokenBucket:
    global _bucket
    if _bucket is None:
        s = get_settings()
        _bucket = TokenBucket(rate=s.rate_limit_per_minute, burst=s.rate_limit_burst)
    return _bucket


async def check_rate_limit(request: Request) -> None:
    """FastAPI middleware dependency: check rate limit for the caller.

    Uses the caller's IP address or X-User-Id header as the rate limit key.
    """
    limiter = get_rate_limiter()
    # Use X-User-Id if available (set by APIM), otherwise fall back to client IP
    user_id = request.headers.get("X-User-Id", "")
    client_host = request.client.host if request.client else "unknown"
    key = user_id or client_host

    if not limiter.consume(key):
        security_event(
            "rate_limited",
            "Per-user rate limit exceeded",
            caller_oid=user_id,
            client_ip=client_ip_of(request),
            level=logging.INFO,
        )
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded. Please try again later.",
            headers={"Retry-After": "60"},
        )
