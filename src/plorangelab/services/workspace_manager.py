"""Manage temporary analysis workspaces owned by one authentication session.

Each workspace owns a RangeManager and may reference an equity job.
The manager shares application-wide engine resources and does not own an executor.
Workspace inactivity expiration is checked on lookup; unfinished jobs prevent
inactivity expiration. Authentication revocation overrides that protection.
"""

from dataclasses import dataclass, field
from secrets import token_urlsafe
from threading import Event, Lock
from time import monotonic

from plorangelab.bootstrap import EngineResources

from .equity_job import EquityJob
from .range_manager import RangeManager

WORKSPACE_TTL = 30 * 60


@dataclass
class Workspace:
    """Store mutable analysis state and workspace lifecycle metadata.

    Attributes:
        manager: RangeManager containing player and board state.
        last_activity: Last recorded activity on the monotonic clock.
        equity_job: Current equity job, if any.
        lock: Protects mutable state during coordinated access.
        closed: Whether this individual workspace has been invalidated.
        owner_closed: Shared threading.Event set when the owning manager is
            invalidated. Standalone workspaces have their own unset event.

    Notes:
        Access to the RangeManager and equity_job is not automatically locked.
        Callers must acquire the workspace lock and check both closure flags
        before operating on mutable state.
    """

    manager: RangeManager
    last_activity: float
    equity_job: EquityJob | None = None
    lock: Lock = field(default_factory=Lock, repr=False)
    closed: bool = False
    owner_closed: Event = field(default_factory=Event, repr=False)

    def touch(self) -> None:
        """Refresh activity while the workspace and its owner remain open.

        Uses the monotonic clock and updates the timestamp under the workspace lock.
        """

        with self.lock:
            if not self.closed and not self.owner_closed.is_set():
                self.last_activity = monotonic()

    def is_job_running(self) -> bool:
        """Check whether an equity job is still pending or executing.

        Returns True when a job exists and its future has not completed,
        or when the job has not yet been assigned a future.

        A cancellation request alone does not make a job finished.
        """

        job = self.equity_job

        return job is not None and (job.future is None or not job.future.done())


class WorkspaceManagerClosedError(Exception):
    """Raised when creating a workspace in a closed manager."""


class WorkspaceManager:
    """Own the workspace registry for one authentication session.

    Each workspace has an independent RangeManager using shared engine resources.
    The registry lock protects creation, lookup, and removal of entries.
    Individual workspace locks protect their mutable state and lifecycle.

    A shared threading.Event invalidates the manager and stale workspace
    references before blocking cleanup starts. Closure is permanent; operations
    that have already passed their guards may finish during cleanup.

    Inactivity expiration is checked only on lookup. This manager has no
    background cleanup task and does not own the equity executor.
    """

    def __init__(self, resources: EngineResources):
        self.workspaces: dict[str, Workspace] = {}
        self.resources = resources
        self.lock = Lock()
        self._closing = Event()

    @property
    def closed(self) -> bool:
        """Return whether permanent invalidation has been requested."""

        return self._closing.is_set()

    def request_close(self) -> None:
        """Signal permanent invalidation without taking registry or workspace locks.

        The event is shared with every owned workspace. This method does not remove
        registry entries or cancel jobs; close() performs that cleanup.
        """
        self._closing.set()

    def create_workspace(
        self,
    ) -> str:
        """Create a workspace and return its randomly generated identifier.

        Initializes an independent RangeManager with shared engine resources under
        the registry lock. The second closure check detects invalidation during
        construction; if invalidation races with insertion, the workspace shares
        the set closure event and close() removes it.

        Raises:
            WorkspaceManagerClosedError: If manager closure is detected.
        """

        with self.lock:
            if self.closed:
                raise WorkspaceManagerClosedError

            workspace_id = token_urlsafe(32)
            manager = RangeManager(self.resources)
            now = monotonic()
            if self.closed:
                raise WorkspaceManagerClosedError

            self.workspaces[workspace_id] = Workspace(
                manager=manager,
                last_activity=now,
                owner_closed=self._closing,
            )

            return workspace_id

    def get_workspace(self, workspace_id: str) -> Workspace | None:
        """Retrieve an open workspace and refresh its activity timestamp.

        Return None if the manager or workspace is closed, the identifier is unknown,
        or inactivity exceeds WORKSPACE_TTL without an unfinished equity job.
        Expired workspaces are marked closed and removed from the registry.

        Args:
            workspace_id: Identifier returned by create_workspace().

        Notes:
            Returning a workspace does not prevent later invalidation. Callers must
            recheck individual and owner closure under the workspace lock before use.
        """

        with self.lock:
            if self.closed:
                return None
            workspace = self.workspaces.get(workspace_id)

        if workspace is None:
            return None

        with workspace.lock:
            if workspace.closed or workspace.owner_closed.is_set():
                return None

            now = monotonic()
            # Keep workspaces alive while their equity jobs are unfinished,
            # even if the inactivity timeout has elapsed.
            if (
                not workspace.is_job_running()
                and now - workspace.last_activity > WORKSPACE_TTL
            ):
                workspace.closed = True
            else:
                workspace.last_activity = now
                return workspace

        # Remove only the workspace instance we expired. Avoid deleting
        # a different entry if the registry changed meanwhile.
        with self.lock:
            if self.workspaces.get(workspace_id) is workspace:
                del self.workspaces[workspace_id]

        return None

    def delete_workspace(self, workspace_id: str) -> None:
        """Close and remove a workspace, doing nothing for an unknown identifier.

        Under the workspace lock, mark it closed and request cooperative cancellation
        of any unfinished equity job. Remove the registry entry only if it still
        references the same workspace instance.

        This operation does not wait for the equity worker to terminate.
        """

        with self.lock:
            workspace = self.workspaces.get(workspace_id)

        if workspace is None:
            return

        with workspace.lock:
            if not workspace.closed:
                workspace.closed = True

                if workspace.is_job_running():
                    workspace.equity_job.cancel()

        with self.lock:
            if self.workspaces.get(workspace_id) is workspace:
                del self.workspaces[workspace_id]

    def clear(self) -> None:
        """Delete a snapshot of the currently registered workspaces.

        Delegates to delete_workspace(), including cancellation requests for unfinished
        jobs. Does not permanently invalidate the manager or wait for workers.
        """

        with self.lock:
            ids = list(self.workspaces)

        for workspace_id in ids:
            self.delete_workspace(workspace_id)

    def close(self) -> None:
        """Permanently invalidate the manager and clean up its registered workspaces.

        Signals closure before taking the registry lock, then removes workspaces
        and requests job cancellation. May block waiting for workspace locks; offload
        from the event loop. Does not wait for running equity workers to terminate.
        """
        self.request_close()
        self.clear()
