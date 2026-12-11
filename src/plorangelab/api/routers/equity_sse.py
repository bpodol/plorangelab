"""Submit equity jobs for authenticated workspaces and stream results with SSE.

The submission endpoint schedules work in the shared thread pool and returns
a job ID immediately. A separate endpoint requests cooperative cancellation.
Clients receive the latest progress and terminal results or errors.

Execution belongs to EquityJob, not to the SSE connection. Disconnecting
or reconnecting does not cancel a job, but authentication revocation closes
owned workspaces and requests cancellation.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from concurrent.futures import CancelledError
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from plorangelab.equity import EquityResult, SamplingExhaustedError
from plorangelab.services.equity_job import EquityJob, start_equity_job
from plorangelab.services.workspace_manager import Workspace

from ..dependencies import AuthSessionDep, WorkspaceDep, locked_workspace
from ..schemas import (
    EquityDetailsSSE,
    EquityRequest,
    EquityResponseSSE,
    EquityStreamEvent,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/workspaces/{workspace_id}/equity",
    tags=["equity"],
)

TERMINAL_STATUSES = {"completed", "cancelled", "failed"}
HEARTBEAT_SECONDS = 15


def _get_job(workspace: Workspace, job_id: str) -> EquityJob:
    """Return the workspace's current job or raise HTTP 404.

    Only the current job is addressable. The workspace guard protects lookup
    against concurrent replacement and checks individual and owner closure.
    """
    with locked_workspace(workspace):
        job = workspace.equity_job
        if job is None or job.job_id != job_id:
            raise HTTPException(404, "Equity job not found")
        return job


@router.post("", status_code=202, response_model=EquityResponseSSE)
def submit_equity(
    request: EquityRequest,
    workspace: WorkspaceDep,
    http_request: Request,
) -> EquityResponseSSE:
    """Accept an equity calculation and return its ID without waiting.

    Under the workspace lock, reject overlapping jobs and fewer than two active
    players. The calculation runs in the shared executor; HTTP 202 indicates
    acceptance, not completion. Results arrive through SSE.
    """
    with locked_workspace(workspace):
        if workspace.is_job_running():
            raise HTTPException(status_code=409, detail="Calculation already running")

        if workspace.manager.active_player_count < 2:
            raise HTTPException(status_code=422, detail="Invalid player count")

        job = start_equity_job(
            manager=workspace.manager,
            executor=http_request.app.state.executor,
            target_moe=request.target_moe,
            on_finished=workspace.touch,
        )
        workspace.equity_job = job

    return EquityResponseSSE(
        status="starting",
        job_id=job.job_id,
    )


@router.post("/{job_id}/cancel", status_code=202, response_model=EquityResponseSSE)
def cancel_equity(job_id: str, workspace: WorkspaceDep) -> EquityResponseSSE:
    """Request cooperative cancellation of the workspace's current job.

    Setting the cancellation event does not immediately stop the worker. An
    otherwise authorized stream can report the eventual terminal status.
    """
    with locked_workspace(workspace):
        job = workspace.equity_job
        if job is None or job.job_id != job_id:
            raise HTTPException(404, "Equity job not found")
        if not workspace.is_job_running():
            raise HTTPException(409, "No running calculation")
        job.cancel()

    return EquityResponseSSE(status="cancelling", job_id=job.job_id)


@router.get("/{job_id}/events")
def stream_equity_events(
    job_id: str,
    workspace: WorkspaceDep,
    http_request: Request,
    auth_session: AuthSessionDep,
) -> StreamingResponse:
    """Stream a workspace job's latest progress and eventual terminal outcome.

    The stream reads EquityJob snapshots rather than queueing every update.
    Reconnecting replaces the previous subscriber; missed updates are not replayed.
    Disconnecting or replacing a stream does not cancel the calculation.

    Authentication is checked before subscription and event emission. Revocation
    wakes the stream, and the wait is bounded by the remaining authentication
    lifetime and heartbeat interval. No terminal result is guaranteed after
    revocation or expiration. Already emitted data cannot be recalled.

    Events use the default SSE message type (``data: <JSON>``). An authorized
    stream closes after a terminal result or error.
    """
    job = _get_job(workspace, job_id)

    async def events() -> AsyncIterator[str]:
        """Bridge worker notifications and authentication revocation to the SSE stream."""
        loop = asyncio.get_running_loop()
        changed = asyncio.Event()
        last_progress: EquityResult | None = None

        def authorized() -> bool:
            return (
                not auth_session.revoked.is_set()
                and datetime.now(UTC) < auth_session.expires_at
            )

        def wake() -> None:
            # Notifications can arrive outside the event-loop thread; asyncio
            # events must be set via the loop's thread-safe scheduler.
            try:
                loop.call_soon_threadsafe(changed.set)
            except RuntimeError:
                # The event loop may have closed after disconnection.
                pass

        # Only one stream subscribes at a time. A newer connection wakes the
        # displaced stream so it can notice the replacement and exit.
        if not authorized():
            return
        job.subscribe(wake)
        revocation_task = asyncio.create_task(auth_session.revoked.wait())

        try:
            while True:
                # Clear before reading job state: if an update arrives during
                # the read, its notification remains set for the next wait.
                changed.clear()

                if await http_request.is_disconnected() or not authorized():
                    return

                # A reconnect may have replaced this stream's callback.
                if not job.is_subscriber(wake):
                    return

                job_snapshot = job.get_snapshot()
                job_status = job_snapshot.status

                if job_snapshot.status in TERMINAL_STATUSES:
                    # Future.result() re-raises exceptions from the worker.
                    # Keep those separate from response validation errors.
                    try:
                        assert job.future is not None
                        result = job.future.result()

                    except SamplingExhaustedError as exc:
                        data = EquityStreamEvent(
                            job_id=job.job_id, status=job_status, error=str(exc)
                        )

                        if not authorized():
                            return
                        yield f"data: {data.model_dump_json()}\n\n"
                        return

                    except CancelledError:
                        data = EquityStreamEvent(
                            job_id=job.job_id,
                            status=job_status,
                            error="Job had been cancelled",
                        )

                        if not authorized():
                            return
                        yield f"data: {data.model_dump_json()}\n\n"
                        return

                    except Exception:
                        logger.exception("Equity job %s failed", job.job_id)

                        data = EquityStreamEvent(
                            job_id=job.job_id,
                            status=job_status,
                            error="Internal calculation error",
                        )

                        if not authorized():
                            return
                        yield f"data: {data.model_dump_json()}\n\n"
                        return

                    # The calculation succeeded; validate the API payload
                    # independently so a schema error is not blamed on the engine.
                    try:
                        data = EquityStreamEvent(
                            job_id=job.job_id,
                            status=job_status,
                            details=EquityDetailsSSE.model_validate(result),
                        )

                        if not authorized():
                            return
                        yield f"data: {data.model_dump_json()}\n\n"
                        return

                    except ValidationError:
                        logger.exception(
                            "Result model validation for job %s failed", job.job_id
                        )

                        data = EquityStreamEvent(
                            job_id=job.job_id,
                            status="failed",
                            error="Internal server error",
                        )

                        if not authorized():
                            return
                        yield f"data: {data.model_dump_json()}\n\n"
                        return
                else:
                    progress = job_snapshot.progress

                    # EquityJob replaces progress objects on every update.
                    # Identity comparison prevents duplicate events on wakeups.
                    if progress is not None and progress is not last_progress:
                        last_progress = progress

                        try:
                            data = EquityStreamEvent(
                                job_id=job.job_id,
                                status=job_status,
                                details=EquityDetailsSSE.model_validate(
                                    job_snapshot.progress
                                ),
                            )

                        except ValidationError:
                            logger.exception(
                                "Progress model validation for job %s failed",
                                job.job_id,
                            )

                        else:
                            if not authorized():
                                return
                            yield f"data: {data.model_dump_json()}\n\n"

                remaining = (
                    auth_session.expires_at - datetime.now(UTC)
                ).total_seconds()
                if not authorized():
                    return
                notification = asyncio.create_task(changed.wait())
                try:
                    done, _ = await asyncio.wait(
                        (notification, revocation_task),
                        timeout=min(HEARTBEAT_SECONDS, max(0.0, remaining)),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    notification.cancel()
                    await asyncio.gather(notification, return_exceptions=True)

                if not authorized():
                    return
                if not done:
                    # SSE comments keep idle connections alive without sending
                    # an application event to the frontend.
                    yield ": heartbeat\n\n"
        finally:
            # unsubscribe() checks callback identity, so an older stream
            # cannot remove the subscriber installed by a reconnect.
            job.unsubscribe(wake)

            revocation_task.cancel()
            await asyncio.gather(revocation_task, return_exceptions=True)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )
