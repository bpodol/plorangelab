"""Test bounded password execution, cancellation, and resource cleanup."""

import asyncio
import threading
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from unittest.mock import Mock

import pytest

from plorangelab.services.password_executor import (
    PasswordExecutor,
    PasswordExecutorFullError,
)

TIMEOUT = 5.0


@asynccontextmanager
async def managed_executor(
    **kwargs: int,
) -> AsyncGenerator[PasswordExecutor]:
    """Release real worker threads even if an assertion fails."""
    executor = PasswordExecutor(**kwargs)
    try:
        yield executor
    finally:
        await executor.shutdown()


class BlockingJob:
    """Signal entry from a worker thread, then wait for explicit release."""

    def __init__(self, error: Exception | None = None) -> None:
        self.started = asyncio.Event()
        self.release = threading.Event()
        self._loop = asyncio.get_running_loop()
        self._error = error

    def __call__(self) -> str:
        self._loop.call_soon_threadsafe(self.started.set)
        if not self.release.wait(timeout=2 * TIMEOUT):
            raise TimeoutError("Test did not release the worker")
        if self._error is not None:
            raise self._error
        return "finished"


async def start_submission(
    executor: PasswordExecutor,
    job: Callable[[], str],
) -> asyncio.Task[str]:
    """Return after the submission coroutine has reached its first await."""
    entered = asyncio.Event()

    async def submit() -> str:
        entered.set()
        return await executor.submit(job)

    task = asyncio.create_task(submit())
    await asyncio.wait_for(entered.wait(), timeout=TIMEOUT)
    return task


@pytest.mark.parametrize("max_workers", [0, -1])
def test_rejects_invalid_worker_count(max_workers: int) -> None:
    with pytest.raises(ValueError, match="At least one worker"):
        PasswordExecutor(max_workers=max_workers)


@pytest.mark.parametrize("max_pending", [-1, 0, 1])
def test_rejects_pending_limit_below_worker_count(max_pending: int) -> None:
    with pytest.raises(ValueError, match="Pending limit"):
        PasswordExecutor(max_workers=2, max_pending=max_pending)


@pytest.mark.asyncio
async def test_submit_forwards_arguments_and_returns_result_off_loop() -> None:
    event_loop_thread = threading.get_ident()

    def job(value: str, /, suffix: str, *, repeat: int) -> tuple[str, int]:
        return (value + suffix) * repeat, threading.get_ident()

    async with managed_executor(max_workers=1, max_pending=1) as executor:
        result, worker_thread = await executor.submit(job, "a", "b", repeat=2)

        assert result == "abab"
        assert worker_thread != event_loop_thread
        assert await executor.submit(lambda: False) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configuration", "workers", "capacity"),
    [({}, 2, 12), ({"max_workers": 2, "max_pending": 3}, 2, 3)],
    ids=["default-policy", "custom-policy"],
)
async def test_bounds_running_and_queued_jobs(
    configuration: dict[str, int],
    workers: int,
    capacity: int,
) -> None:
    async with managed_executor(**configuration) as executor:
        jobs = [BlockingJob() for _ in range(capacity)]
        tasks: list[asyncio.Task[str]] = []
        rejected_job = Mock(return_value="unexpected")
        try:
            for job in jobs[:workers]:
                tasks.append(await start_submission(executor, job))
                await asyncio.wait_for(job.started.wait(), timeout=TIMEOUT)

            for job in jobs[workers:]:
                tasks.append(await start_submission(executor, job))

            # All worker threads are blocked; admitted jobs cannot finish yet.
            assert all(job.started.is_set() for job in jobs[:workers])
            assert not any(job.started.is_set() for job in jobs[workers:])
            assert not any(task.done() for task in tasks)

            with pytest.raises(PasswordExecutorFullError):
                await executor.submit(rejected_job)
            rejected_job.assert_not_called()

            # Exactly one completed operation frees one admission slot.
            jobs[0].release.set()
            assert await asyncio.wait_for(tasks[0], timeout=TIMEOUT) == "finished"
            replacement = BlockingJob()
            jobs.append(replacement)
            tasks.append(await start_submission(executor, replacement))
            assert not tasks[-1].done()
            with pytest.raises(PasswordExecutorFullError):
                await executor.submit(rejected_job)
            rejected_job.assert_not_called()
        finally:
            for job in jobs:
                job.release.set()
            results = await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout=TIMEOUT
            )

        assert results == ["finished"] * (capacity + 1)
        assert all(job.started.is_set() for job in jobs)
        assert await executor.submit(lambda: "available") == "available"


@pytest.mark.asyncio
async def test_job_failure_propagates_and_releases_capacity() -> None:
    error = RuntimeError("Password operation failed")

    def fail() -> None:
        raise error

    async with managed_executor(max_workers=1, max_pending=1) as executor:
        with pytest.raises(RuntimeError) as exc_info:
            await executor.submit(fail)

        assert exc_info.value is error
        assert await executor.submit(lambda: "available") == "available"


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
async def test_submission_failure_restores_capacity(
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[BaseException],
) -> None:
    error = error_type("Executor submission failed")
    job = Mock(return_value="available")
    loop = asyncio.get_running_loop()

    async with managed_executor(max_workers=1, max_pending=1) as executor:
        with monkeypatch.context() as patch:
            run_in_executor = Mock(side_effect=error)
            patch.setattr(loop, "run_in_executor", run_in_executor)
            with pytest.raises(error_type) as exc_info:
                await executor.submit(job)
            assert exc_info.value is error
            run_in_executor.assert_called_once()
            job.assert_not_called()

        assert await executor.submit(job) == "available"
        job.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("worker_fails", [False, True])
async def test_cancelled_running_submission_retains_slot_until_worker_finishes(
    monkeypatch: pytest.MonkeyPatch,
    worker_fails: bool,
) -> None:
    job = BlockingJob(RuntimeError("Abandoned job failed") if worker_fails else None)
    loop = asyncio.get_running_loop()
    original_run_in_executor = loop.run_in_executor
    futures: list[asyncio.Future[str]] = []
    exception_reads: list[Mock] = []
    completed = asyncio.Event()

    def capture_future(pool, function, *args):
        future = original_run_in_executor(pool, function, *args)
        read_exception = Mock(wraps=future.exception)
        monkeypatch.setattr(future, "exception", read_exception)
        futures.append(future)
        exception_reads.append(read_exception)
        return future

    async with managed_executor(max_workers=1, max_pending=1) as executor:
        with monkeypatch.context() as patch:
            patch.setattr(loop, "run_in_executor", capture_future)
            task = await start_submission(executor, job)
        try:
            await asyncio.wait_for(job.started.wait(), timeout=TIMEOUT)
            assert len(futures) == 1
            future = futures[0]
            # Registered after the executor's callback: when this event is set,
            # the executor has already had the opportunity to release its slot.
            future.add_done_callback(lambda _: completed.set())

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=TIMEOUT)

            assert not future.done()
            with pytest.raises(PasswordExecutorFullError):
                await executor.submit(lambda: "too early")

            job.release.set()
            await asyncio.wait_for(completed.wait(), timeout=TIMEOUT)
            assert future.done()
            assert not future.cancelled()
            # Even an abandoned worker exception must be retrieved.
            exception_reads[0].assert_called()
            assert await executor.submit(lambda: "available") == "available"
        finally:
            job.release.set()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_queued_submission_retains_slot_and_still_executes() -> None:
    async with managed_executor(max_workers=1, max_pending=2) as executor:
        running = BlockingJob()
        queued = BlockingJob()
        tasks: list[asyncio.Task[str]] = []
        try:
            tasks.append(await start_submission(executor, running))
            await asyncio.wait_for(running.started.wait(), timeout=TIMEOUT)
            queued_task = await start_submission(executor, queued)
            tasks.append(queued_task)
            assert not queued.started.is_set()

            queued_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(queued_task, timeout=TIMEOUT)
            with pytest.raises(PasswordExecutorFullError):
                await executor.submit(lambda: "too early")

            running.release.set()
            assert await asyncio.wait_for(tasks[0], timeout=TIMEOUT) == "finished"
            await asyncio.wait_for(queued.started.wait(), timeout=TIMEOUT)

            # The abandoned queued job now executes, leaving one free slot.
            replacement = BlockingJob()
            tasks.append(await start_submission(executor, replacement))
            try:
                with pytest.raises(PasswordExecutorFullError):
                    await executor.submit(lambda: "too early")
            finally:
                replacement.release.set()
            queued.release.set()
            assert await asyncio.wait_for(tasks[-1], timeout=TIMEOUT) == "finished"
            assert await executor.submit(lambda: "available") == "available"
        finally:
            running.release.set()
            queued.release.set()
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_shutdown_cancels_queued_jobs_and_waits_for_running_job() -> None:
    async with managed_executor(max_workers=1, max_pending=2) as executor:
        running = BlockingJob()
        queued = Mock(return_value="must not run")
        running_task = await start_submission(executor, running)
        queued_task = None
        shutdown_task = None
        try:
            await asyncio.wait_for(running.started.wait(), timeout=TIMEOUT)
            queued_task = await start_submission(executor, queued)
            shutdown_task = asyncio.create_task(executor.shutdown())

            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(queued_task), timeout=TIMEOUT)

            queued.assert_not_called()
            assert executor._pending == 1
            assert not shutdown_task.done()
            assert not running_task.done()
            with pytest.raises(RuntimeError, match="Password executor is closed"):
                await executor.submit(lambda: "not accepted")

            running.release.set()
            assert await asyncio.wait_for(running_task, timeout=TIMEOUT) == "finished"
            await asyncio.wait_for(shutdown_task, timeout=TIMEOUT)
            queued.assert_not_called()
        finally:
            running.release.set()
            tasks = [
                task
                for task in (running_task, queued_task, shutdown_task)
                if task is not None
            ]
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_shutdown_of_idle_executor_rejects_new_jobs() -> None:
    async with managed_executor() as executor:
        await executor.shutdown()
        job = Mock()
        with pytest.raises(RuntimeError, match="Password executor is closed"):
            await executor.submit(job)
        job.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_already_completed_future_releases_capacity(
    monkeypatch: pytest.MonkeyPatch,
    fails: bool,
) -> None:
    loop = asyncio.get_running_loop()

    def immediate_completion(pool, job):
        future = loop.create_future()

        try:
            future.set_result(job())
        except ValueError as exc:
            future.set_exception(exc)

        return future

    def fail() -> None:
        raise ValueError("Job failed")

    async with managed_executor(
        max_workers=1,
        max_pending=1,
    ) as executor:
        with monkeypatch.context() as patch:
            patch.setattr(
                loop,
                "run_in_executor",
                immediate_completion,
            )

            if fails:
                with pytest.raises(ValueError, match="Job failed"):
                    await executor.submit(fail)
            else:
                assert await executor.submit(lambda: "first") == "first"

            assert await executor.submit(lambda: "second") == "second"


@pytest.mark.asyncio
async def test_shutdown_uses_wait_and_cancel_futures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = PasswordExecutor()

    shutdown = Mock(wraps=executor._executor.shutdown)
    monkeypatch.setattr(executor._executor, "shutdown", shutdown)

    await executor.shutdown()

    shutdown.assert_called_once_with(
        wait=True,
        cancel_futures=True,
    )
