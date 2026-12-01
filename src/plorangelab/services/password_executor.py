import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")


class PasswordExecutorFullError(Exception):
    """Raised when the password executor has no available capacity."""


class PasswordExecutor:
    """Execute password operations with bounded concurrency.

    Limits the total number of running and queued operations.

    Designed for access from a single asyncio event loop.
    """

    def __init__(
        self,
        max_workers: int = 2,
        max_pending: int = 12,
    ) -> None:
        if max_workers < 1:
            raise ValueError("At least one worker is required")

        if max_pending < max_workers:
            raise ValueError("Pending limit must be at least max_workers")

        self._executor = ThreadPoolExecutor(max_workers=max_workers)
        self._max_pending = max_pending
        self._pending = 0
        self._closed = False

    async def submit(
        self,
        job: Callable[P, T],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        if self._closed:
            raise RuntimeError("Password executor is closed")

        if self._pending >= self._max_pending:
            raise PasswordExecutorFullError

        self._pending += 1

        try:
            future = asyncio.get_running_loop().run_in_executor(
                self._executor,
                partial(job, *args, **kwargs),
            )
        except BaseException:
            self._pending -= 1
            raise

        if future.done():
            self._on_done(future)
        else:
            future.add_done_callback(self._on_done)

        return await asyncio.shield(future)

    def _on_done(self, future: asyncio.Future[T]) -> None:
        if not future.cancelled():
            future.exception()

        self._pending -= 1

    async def shutdown(self) -> None:
        self._closed = True

        await asyncio.to_thread(
            self._executor.shutdown,
            wait=True,
            cancel_futures=True,
        )
