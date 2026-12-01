import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic


@dataclass
class TokenBucket:
    tokens: float
    last_updated: float


class RateLimiter:
    """Implement an in-memory token bucket rate limiter.

    Designed for access from a single asyncio event loop.
    Not thread-safe or shared across processes.

    Refill rate is expressed in tokens per second.
    """

    def __init__(
        self,
        capacity: int,
        refill_rate: float,
        *,
        clock: Callable[[], float] = monotonic,
        cleanup_interval: float = 60,
    ) -> None:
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
        """Attempt to consume one token.

        Returns:
            A tuple containing whether the request is allowed
            and the number of seconds until another attempt
            can be accepted. The retry time is zero on success.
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
        """Remove buckets that have fully replenished."""
        now = self._clock()

        full_keys = [
            key
            for key, bucket in self._buckets.items()
            if self._available_tokens(bucket, now) >= self._capacity
        ]

        for key in full_keys:
            del self._buckets[key]

    async def cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(self._cleanup_interval)
            self.remove_full_buckets()
