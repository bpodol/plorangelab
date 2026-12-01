"""Run synchronous password operations in a dedicated, bounded worker pool."""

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

    Limits both the number of worker threads and the total number of
    outstanding operations, including running and queued jobs. Submissions
    are rejected immediately when the outstanding limit is reached.

    Designed for access from a single asyncio event loop. Admission and
    completion accounting run on that loop; jobs run in worker threads.
    The executor is not thread-safe or shared across processes.
    """

    def __init__(
        self,
        max_workers: int = 2,
        max_pending: int = 12,
    ) -> None:
        """Initialize the worker pool and admission limits.

        Args:
            max_workers: Maximum number of worker threads.
            max_pending: Maximum total number of outstanding operations,
                including running and queued jobs.

        Raises:
            ValueError: If max_workers is less than one or max_pending is
                less than max_workers.
        """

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
        """Submit a synchronous job and await its result without blocking.

        Cancelling the awaiting task does not cancel the submitted job.
        Its slot remains occupied until the job completes or is cancelled
        by executor shutdown. Worker exceptions propagate to active callers.

        Raises:
            PasswordExecutorFullError: If all admission slots are occupied.
            RuntimeError: If the executor has been closed.
        """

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
        """Release a slot and retrieve errors even if the caller was cancelled."""

        if not future.cancelled():
            future.exception()

        self._pending -= 1

    async def shutdown(self) -> None:
        """Reject new submissions and shut down the worker pool.

        Cancel queued jobs and wait for running jobs to finish without
        blocking the event loop. Completion callbacks need not all have
        run when this method returns. The executor cannot be reused.
        """

        self._closed = True

        await asyncio.to_thread(
            self._executor.shutdown,
            wait=True,
            cancel_futures=True,
        )
