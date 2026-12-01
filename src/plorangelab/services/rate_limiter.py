"""Provide process-local token bucket rate limiting for keyed requests."""

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic


@dataclass
class TokenBucket:
    """Store the token balance and the clock time of its last update."""

    tokens: float
    last_updated: float


class RateLimiter:
    """Implement an in-memory token bucket rate limiter.

    Each key starts with a full bucket. Tokens replenish continuously
    according to elapsed monotonic time, up to the configured capacity.
    Refill is calculated lazily rather than by a periodic refill task.

    Designed for access from a single asyncio event loop.
    Not thread-safe, shared across processes, or persisted across restarts.

    Buckets that have fully replenished can be removed without changing
    admission behavior. The number of distinct stored keys is not capped.
    """

    def __init__(
        self,
        capacity: int,
        refill_rate: float,
        *,
        clock: Callable[[], float] = monotonic,
        cleanup_interval: float = 60,
    ) -> None:
        """Configure the limiter.

        Args:
            capacity: Maximum tokens per bucket and initial burst size.
            refill_rate: Tokens replenished per second.
            clock: Nondecreasing time source returning seconds.
            cleanup_interval: Seconds between cleanup passes.

        Raises:
            ValueError: If capacity is below one or the refill rate or
                cleanup interval is nonfinite or nonpositive.
        """

        if capacity < 1:
            raise ValueError("Capacity must be at least one")

        if not math.isfinite(refill_rate) or refill_rate <= 0:
            raise ValueError("Refill rate must be finite and positive")

        if not math.isfinite(cleanup_interval) or cleanup_interval <= 0:
            raise ValueError("Cleanup interval must be finite and positive")

        self._capacity = capacity
        self._refill_rate = refill_rate
        self._cleanup_interval = cleanup_interval
        self._clock = clock
        self._buckets: dict[str, TokenBucket] = {}

    def _available_tokens(
        self,
        bucket: TokenBucket,
        now: float,
    ) -> float:
        elapsed = now - bucket.last_updated

        return min(
            self._capacity,
            bucket.tokens + elapsed * self._refill_rate,
        )

    def try_acquire(self, key: str) -> tuple[bool, float]:
        """Attempt to consume one token for a key.

        Update the bucket balance from elapsed time. A rejected attempt
        consumes no token.

        Args:
            key: Identifier of the independent bucket to use.

        Returns:
            A pair of (allowed, retry_after_seconds). The retry time is
            zero on success; otherwise it estimates the time until one
            token is available, assuming no intervening consumption.
        """

        now = self._clock()

        bucket = self._buckets.get(key)

        if bucket is None:
            bucket = TokenBucket(
                tokens=float(self._capacity),
                last_updated=now,
            )
            self._buckets[key] = bucket

        bucket.tokens = self._available_tokens(bucket, now)
        bucket.last_updated = now

        if bucket.tokens >= 1:
            bucket.tokens -= 1
            return True, 0.0

        retry_after = (1 - bucket.tokens) / self._refill_rate

        return False, retry_after

    def remove_full_buckets(self) -> None:
        """Remove fully replenished buckets without consuming any tokens.

        A subsequent attempt for a removed key starts with a full bucket,
        equivalent to retaining its replenished balance.
        """
        now = self._clock()

        full_keys = [
            key
            for key, bucket in self._buckets.items()
            if self._available_tokens(bucket, now) >= self._capacity
        ]

        for key in full_keys:
            del self._buckets[key]

    async def cleanup_loop(self) -> None:
        """Periodically remove full buckets until the owning task is cancelled."""

        while True:
            await asyncio.sleep(self._cleanup_interval)
            self.remove_full_buckets()
