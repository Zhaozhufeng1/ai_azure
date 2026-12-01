"""Tests for the token-bucket rate limiter (Phase 2.5).

Tests TokenBucket consumption, refill behavior, and the FastAPI
middleware dependency check_rate_limit.
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from stss_shared.rate_limiter import TokenBucket, check_rate_limit, get_rate_limiter


class TestTokenBucket:
    """TokenBucket should enforce rate limits correctly."""

    def test_consume_allows_within_limit(self) -> None:
        bucket = TokenBucket(rate=60, burst=10)
        assert bucket.consume("user-1") is True

    def test_consume_exhausts_burst(self) -> None:
        bucket = TokenBucket(rate=60, burst=3)
        assert bucket.consume("user-1") is True
        assert bucket.consume("user-1") is True
        assert bucket.consume("user-1") is True
        # Fourth call should fail (burst exhausted)
        assert bucket.consume("user-1") is False

    def test_different_keys_independent(self) -> None:
        bucket = TokenBucket(rate=60, burst=2)
        assert bucket.consume("user-a") is True
        assert bucket.consume("user-a") is True
        assert bucket.consume("user-a") is False  # user-a exhausted
        assert bucket.consume("user-b") is True  # user-b still has tokens

    def test_refill_over_time(self) -> None:
        """Tokens should refill based on elapsed time."""
        bucket = TokenBucket(rate=60, burst=5)
        # Exhaust all tokens
        for _ in range(5):
            bucket.consume("user-1")
        assert bucket.consume("user-1") is False

        # Simulate 1 second passing — should get ~1 token back (60 tokens/min = 1/sec)
        # We need to manipulate time. Since TokenBucket uses time.monotonic(),
        # we can't easily mock it. Instead, verify the refill formula works.
        # After 1 second, tokens should be > 0
        bucket._last_refill["user-1"] = time.monotonic() - 1.0  # Pretend 1s passed
        bucket._tokens["user-1"] = 0.0  # Reset to 0

        # Now consume should trigger refill
        result = bucket.consume("user-1")
        # After 1 second at 60 tokens/min, we should have ~1 token
        assert result is True

    def test_burst_cap(self) -> None:
        """Tokens should not exceed burst limit even after long idle."""
        bucket = TokenBucket(rate=60, burst=5)
        # Use 2 tokens
        bucket.consume("user-1")
        bucket.consume("user-1")
        # Allow small floating point tolerance
        assert bucket._tokens["user-1"] == pytest.approx(3.0, rel=1e-5)  # 5 - 2 = 3

        # Simulate 1 hour passing
        bucket._last_refill["user-1"] = time.monotonic() - 3600
        bucket.consume("user-1")  # Triggers refill
        # Should be capped at burst (5), not 60
        assert bucket._tokens["user-1"] == pytest.approx(4.0, rel=1e-5)  # 5 - 1 (consumed)

    def test_consume_multiple_tokens(self) -> None:
        bucket = TokenBucket(rate=60, burst=10)
        assert bucket.consume("user-1", tokens=5) is True
        assert bucket.consume("user-1", tokens=5) is True
        assert bucket.consume("user-1", tokens=1) is False  # Only 0 left

    def test_zero_rate(self) -> None:
        """With rate=0, no tokens should ever be available."""
        bucket = TokenBucket(rate=0, burst=0)
        assert bucket.consume("user-1") is False


class TestGetRateLimiter:
    """get_rate_limiter() should return a singleton TokenBucket."""

    def test_returns_token_bucket(self) -> None:
        limiter = get_rate_limiter()
        assert isinstance(limiter, TokenBucket)

    def test_singleton(self) -> None:
        limiter1 = get_rate_limiter()
        limiter2 = get_rate_limiter()
        assert limiter1 is limiter2


class TestCheckRateLimit:
    """check_rate_limit FastAPI dependency should enforce limits."""

    @pytest.fixture(autouse=True)
    def _reset_bucket(self) -> None:
        """Reset the rate limiter bucket before each test."""
        import stss_shared.rate_limiter as rl

        rl._bucket = TokenBucket(rate=60, burst=10)

    @pytest.mark.asyncio
    async def test_allows_request_within_limit(self) -> None:
        request = MagicMock()
        request.headers = {"X-User-Id": "test-user"}
        request.client = MagicMock()
        request.client.host = "127.0.0.1"

        # Should not raise
        await check_rate_limit(request)

    @pytest.mark.asyncio
    async def test_blocks_request_over_limit(self) -> None:
        """After exhausting burst, should raise 429."""
        import stss_shared.rate_limiter as rl

        rl._bucket = TokenBucket(rate=1, burst=1)

        request = MagicMock()
        request.headers = {"X-User-Id": "test-user"}
        request.client = MagicMock()
        request.client.host = "127.0.0.1"

        # First request should pass
        await check_rate_limit(request)

        # Second request should fail
        with pytest.raises(HTTPException) as exc:
            await check_rate_limit(request)
        assert exc.value.status_code == 429
        assert "Rate limit exceeded" in exc.value.detail

    @pytest.mark.asyncio
    async def test_uses_x_user_id_header(self) -> None:
        """X-User-Id header should take priority over client IP."""
        import stss_shared.rate_limiter as rl

        rl._bucket = TokenBucket(rate=1, burst=1)

        request = MagicMock()
        request.headers = {"X-User-Id": "specific-user"}
        request.client = MagicMock()
        request.client.host = "127.0.0.1"

        await check_rate_limit(request)

        # Different user should have their own bucket
        request2 = MagicMock()
        request2.headers = {"X-User-Id": "different-user"}
        request2.client = MagicMock()
        request2.client.host = "127.0.0.1"

        await check_rate_limit(request2)  # Should pass — different key

    @pytest.mark.asyncio
    async def test_falls_back_to_client_ip(self) -> None:
        """Without X-User-Id, should use client IP."""
        import stss_shared.rate_limiter as rl

        rl._bucket = TokenBucket(rate=1, burst=1)

        request = MagicMock()
        request.headers = {}
        request.client = MagicMock()
        request.client.host = "10.0.0.1"

        await check_rate_limit(request)

        # Same IP should be blocked
        with pytest.raises(HTTPException):
            await check_rate_limit(request)

    @pytest.mark.asyncio
    async def test_handles_no_client(self) -> None:
        """Should handle case where request.client is None."""
        import stss_shared.rate_limiter as rl

        rl._bucket = TokenBucket(rate=60, burst=10)

        request = MagicMock()
        request.headers = {}
        request.client = None

        # Should not crash — uses "unknown" as key
        await check_rate_limit(request)
