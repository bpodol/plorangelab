import asyncio
import math
from types import SimpleNamespace

import pytest

from plorangelab.services import rate_limiter
from plorangelab.services.rate_limiter import RateLimiter


class FakeClock:
    """Provide deterministic monotonic time for rate limiter tests."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.mark.parametrize("capacity", [0, -1])
def test_rejects_invalid_capacity(capacity: int) -> None:
    with pytest.raises(ValueError, match="Capacity must be at least one"):
        RateLimiter(capacity=capacity, refill_rate=1.0)


@pytest.mark.parametrize("refill_rate", [0.0, -1.0, math.inf, -math.inf, math.nan])
def test_rejects_invalid_refill_rate(refill_rate: float) -> None:
    with pytest.raises(ValueError, match="Refill rate must be finite and positive"):
        RateLimiter(capacity=1, refill_rate=refill_rate)


@pytest.mark.parametrize("cleanup_interval", [0.0, -1.0, math.inf, -math.inf, math.nan])
def test_rejects_invalid_cleanup_interval(cleanup_interval: float) -> None:
    with pytest.raises(
        ValueError, match="Cleanup interval must be finite and positive"
    ):
        RateLimiter(
            capacity=1,
            refill_rate=1.0,
            cleanup_interval=cleanup_interval,
        )


def test_new_bucket_starts_full(clock: FakeClock) -> None:
    limiter = RateLimiter(capacity=3, refill_rate=0.5, clock=clock)

    assert limiter._buckets == {}

    for _ in range(3):
        assert limiter.try_acquire("alice") == (True, 0.0)

    assert limiter.try_acquire("alice") == (False, 2.0)


def test_default_clock_allows_initial_request() -> None:
    limiter = RateLimiter(capacity=1, refill_rate=1.0)

    assert limiter.try_acquire("alice") == (True, 0.0)


def test_keys_have_independent_buckets(clock: FakeClock) -> None:
    limiter = RateLimiter(capacity=1, refill_rate=0.5, clock=clock)

    assert limiter.try_acquire("alice") == (True, 0.0)
    clock.advance(1.0)
    assert limiter.try_acquire("bob") == (True, 0.0)

    assert limiter.try_acquire("alice") == (False, 1.0)
    assert limiter.try_acquire("bob") == (False, 2.0)


def test_limiter_instances_are_independent(clock: FakeClock) -> None:
    first = RateLimiter(capacity=1, refill_rate=1.0, clock=clock)
    second = RateLimiter(capacity=1, refill_rate=1.0, clock=clock)

    assert first.try_acquire("alice") == (True, 0.0)
    assert first.try_acquire("alice") == (False, 1.0)
    assert second.try_acquire("alice") == (True, 0.0)


def test_partial_refill_and_exact_token_boundary(clock: FakeClock) -> None:
    limiter = RateLimiter(capacity=1, refill_rate=0.5, clock=clock)

    assert limiter.try_acquire("alice") == (True, 0.0)

    clock.advance(1.5)
    assert limiter.try_acquire("alice") == (False, 0.5)

    clock.advance(0.5)
    assert limiter.try_acquire("alice") == (True, 0.0)
    assert limiter.try_acquire("alice") == (False, 2.0)


def test_repeated_rejections_do_not_consume_tokens(clock: FakeClock) -> None:
    limiter = RateLimiter(capacity=1, refill_rate=0.5, clock=clock)

    assert limiter.try_acquire("alice") == (True, 0.0)

    for _ in range(3):
        assert limiter.try_acquire("alice") == (False, 2.0)

    clock.advance(0.5)
    for _ in range(3):
        assert limiter.try_acquire("alice") == (False, 1.5)

    clock.advance(1.5)
    assert limiter.try_acquire("alice") == (True, 0.0)


def test_refill_preserves_fractional_tokens_after_success(clock: FakeClock) -> None:
    limiter = RateLimiter(capacity=2, refill_rate=0.5, clock=clock)

    assert limiter.try_acquire("alice") == (True, 0.0)
    assert limiter.try_acquire("alice") == (True, 0.0)

    clock.advance(3.0)
    assert limiter.try_acquire("alice") == (True, 0.0)
    assert limiter.try_acquire("alice") == (False, 1.0)

    clock.advance(1.0)
    assert limiter.try_acquire("alice") == (True, 0.0)


def test_refill_does_not_exceed_capacity(clock: FakeClock) -> None:
    limiter = RateLimiter(capacity=2, refill_rate=1.0, clock=clock)

    assert limiter.try_acquire("alice") == (True, 0.0)

    clock.advance(100.0)

    assert limiter.try_acquire("alice") == (True, 0.0)
    assert limiter.try_acquire("alice") == (True, 0.0)
    assert limiter.try_acquire("alice") == (False, 1.0)


def test_retry_time_with_non_binary_refill_rate(clock: FakeClock) -> None:
    limiter = RateLimiter(capacity=1, refill_rate=1 / 60, clock=clock)

    assert limiter.try_acquire("alice") == (True, 0.0)

    clock.advance(17.0)
    allowed, retry_after = limiter.try_acquire("alice")

    assert allowed is False
    assert retry_after == pytest.approx(43.0)


def test_cleanup_of_empty_limiter_is_noop(clock: FakeClock) -> None:
    limiter = RateLimiter(capacity=2, refill_rate=1.0, clock=clock)

    limiter.remove_full_buckets()

    assert limiter._buckets == {}


def test_cleanup_removes_only_fully_replenished_buckets(clock: FakeClock) -> None:
    limiter = RateLimiter(capacity=2, refill_rate=1.0, clock=clock)

    # One token missing from alice, two from bob.
    assert limiter.try_acquire("alice") == (True, 0.0)
    assert limiter.try_acquire("bob") == (True, 0.0)
    assert limiter.try_acquire("bob") == (True, 0.0)

    clock.advance(1.0)
    limiter.remove_full_buckets()

    assert set(limiter._buckets) == {"bob"}

    # Alice is recreated with a full bucket; bob still has only one token.
    assert limiter.try_acquire("alice") == (True, 0.0)
    assert limiter.try_acquire("alice") == (True, 0.0)
    assert limiter.try_acquire("alice") == (False, 1.0)

    assert limiter.try_acquire("bob") == (True, 0.0)
    assert limiter.try_acquire("bob") == (False, 1.0)

    clock.advance(2.0)
    limiter.remove_full_buckets()

    assert limiter._buckets == {}


def test_cleanup_preserves_bucket_just_below_capacity(clock: FakeClock) -> None:
    limiter = RateLimiter(capacity=1, refill_rate=0.5, clock=clock)

    assert limiter.try_acquire("alice") == (True, 0.0)

    clock.advance(1.5)
    limiter.remove_full_buckets()

    assert "alice" in limiter._buckets
    assert limiter.try_acquire("alice") == (False, 0.5)

    clock.advance(0.5)
    limiter.remove_full_buckets()

    assert "alice" not in limiter._buckets


def test_repeated_cleanup_does_not_double_count_refill(clock: FakeClock) -> None:
    limiter = RateLimiter(capacity=2, refill_rate=0.5, clock=clock)

    assert limiter.try_acquire("alice") == (True, 0.0)
    assert limiter.try_acquire("alice") == (True, 0.0)

    clock.advance(1.0)
    limiter.remove_full_buckets()
    limiter.remove_full_buckets()

    assert limiter.try_acquire("alice") == (False, 1.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_interval", [None, 7.5, 0.5])
async def test_cleanup_loop_runs_periodically_and_can_be_cancelled(
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_interval: float | None,
) -> None:
    kwargs = {} if cleanup_interval is None else {"cleanup_interval": cleanup_interval}
    limiter = RateLimiter(capacity=2, refill_rate=1.0, clock=clock, **kwargs)
    expected_interval = 60.0 if cleanup_interval is None else cleanup_interval

    assert limiter.try_acquire("alice") == (True, 0.0)
    assert limiter.try_acquire("bob") == (True, 0.0)
    assert limiter.try_acquire("bob") == (True, 0.0)

    sleep_calls: asyncio.Queue[float] = asyncio.Queue()
    wakeups: asyncio.Queue[None] = asyncio.Queue()

    async def controlled_sleep(delay: float) -> None:
        sleep_calls.put_nowait(delay)
        await wakeups.get()

    # Replace only the module's asyncio reference, not asyncio.sleep globally.
    monkeypatch.setattr(
        rate_limiter, "asyncio", SimpleNamespace(sleep=controlled_sleep)
    )

    task = asyncio.create_task(limiter.cleanup_loop())

    try:
        # The loop sleeps before its first cleanup.
        assert await asyncio.wait_for(sleep_calls.get(), timeout=5) == expected_interval
        clock.advance(1.0)
        assert set(limiter._buckets) == {"alice", "bob"}

        wakeups.put_nowait(None)

        # Reaching the next sleep proves the first cleanup completed.
        assert await asyncio.wait_for(sleep_calls.get(), timeout=5) == expected_interval
        assert set(limiter._buckets) == {"bob"}

        clock.advance(1.0)
        wakeups.put_nowait(None)

        assert await asyncio.wait_for(sleep_calls.get(), timeout=5) == expected_interval
        assert limiter._buckets == {}
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

    assert task.cancelled()
