"""Manage process-local authentication sessions and their owned workspaces."""

import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID

from plorangelab.bootstrap import EngineResources

from .workspace_manager import WorkspaceManager

SESSION_TTL = timedelta(hours=24)
CLEANUP_INTERVAL = 3600

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AuthSession:
    """Store authentication metadata and the resources owned by one login.

    User identity and UTC timestamps cannot be reassigned. The workspace manager
    and revocation event are mutable; revoked is an event-loop-owned signal for
    active SSE streams.
    """

    user_id: UUID
    workspace_manager: WorkspaceManager
    created_at: datetime
    expires_at: datetime
    revoked: asyncio.Event = field(
        default_factory=asyncio.Event, repr=False, compare=False
    )


class AuthSessionManager:
    """Own the in-memory authentication session registry and its cleanup tasks.

    Only SHA-256 digests of random bearer tokens are stored as registry keys.
    Sessions have a fixed 24-hour lifetime; lookups do not extend it. Each login
    has its own workspace manager, even for repeated logins by the same user.

    All registry and cleanup-task bookkeeping runs on one asyncio event loop.
    The manager is not thread-safe, shared across processes, or persistent.
    Revocation removes the token and invalidates workspace access before awaiting
    thread-offloaded closure. Already admitted workspace operations may finish.
    Cleanup tasks are retained and shielded from cancellation of their callers.
    """

    def __init__(self, resources: EngineResources) -> None:
        """Initialize the registry using shared engine resources for future workspaces."""

        self._sessions: dict[bytes, AuthSession] = {}
        self._resources = resources
        self._cleanup_tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    def _start_removal(self, token_hash: bytes) -> asyncio.Task[None] | None:
        """Remove a token, signal revocation, and start owned workspace cleanup.

        Returns None for an unknown digest. Otherwise, invalidate the workspace
        manager and notify SSE streams before yielding control to the event loop.
        The potentially blocking close runs in a worker thread.
        """

        session = self._sessions.pop(token_hash, None)
        if session is None:
            return None

        # Invalidate stale references before yielding control to the event loop.
        session.workspace_manager.request_close()
        session.revoked.set()
        task = asyncio.create_task(asyncio.to_thread(session.workspace_manager.close))
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_done)
        return task

    def _cleanup_done(self, task: asyncio.Task[None]) -> None:
        """Release the completed task reference and log cleanup failures."""

        self._cleanup_tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Workspace cleanup failed", exc_info=error)

    async def _remove_session(self, token_hash: bytes) -> None:
        """Invalidate a session and await its shielded workspace cleanup task.

        Cancellation of the caller does not cancel the underlying cleanup task.
        Cleanup exceptions propagate to this caller and are also logged.
        """

        task = self._start_removal(token_hash)
        if task is not None:
            # Request cancellation must not cancel owned cleanup work.
            await asyncio.shield(task)

    def create_session(self, user_id: UUID) -> str:
        """Create an authentication session with an empty workspace manager.

        Return the raw bearer token for secure delivery. Only its digest is stored
        as a registry key. Engine resources are shared across workspace managers.

        Raises:
            RuntimeError: If this authentication manager has been closed.
        """

        if self._closed:
            raise RuntimeError("Authentication session manager is closed")

        token = secrets.token_urlsafe(32)

        token_hash = sha256(token.encode()).digest()
        created_at = datetime.now(UTC)

        self._sessions[token_hash] = AuthSession(
            user_id=user_id,
            workspace_manager=WorkspaceManager(self._resources),
            created_at=created_at,
            expires_at=created_at + SESSION_TTL,
        )

        return token

    async def revoke_session(self, token: str) -> None:
        """Invalidate the presented token and await cleanup of its workspaces.

        An unknown token is a no-op. Unfinished equity jobs receive cancellation
        requests during workspace cleanup; running workers may take time to stop.
        """

        token_hash = sha256(token.encode()).digest()
        await self._remove_session(token_hash)

    async def remove_expired_sessions(self) -> None:
        """Invalidate expired authentication sessions and await their cleanup tasks.

        All selected tokens are removed before awaiting cleanup. Cleanup failures
        are logged without stopping the remaining cleanup tasks or periodic loop.
        """

        now = datetime.now(UTC)

        expired_tokens = [
            token
            for token, session in self._sessions.items()
            if session.expires_at <= now
        ]

        tasks = [
            task
            for token in expired_tokens
            if (task := self._start_removal(token)) is not None
        ]
        await asyncio.gather(
            *(asyncio.shield(task) for task in tasks), return_exceptions=True
        )

    async def get_user_id(self, token: str) -> UUID | None:
        """Return the user ID for a valid token, or None if unavailable.

        Delegates expiration and workspace cleanup to get_session().
        """

        session = await self.get_session(token)
        return session.user_id if session is not None else None

    async def get_session(self, token: str) -> AuthSession | None:
        """Resolve a valid authentication session without extending its lifetime.

        Unknown tokens return None. Expired tokens are invalidated and their
        workspaces cleaned up before returning None. Cleanup errors may propagate.
        """

        token_hash = sha256(token.encode()).digest()
        session = self._sessions.get(token_hash)

        if session is None:
            return None

        if session.expires_at <= datetime.now(UTC):
            await self._remove_session(token_hash)
            return None

        return session

    async def cleanup_loop(self) -> None:
        """Periodically invalidate expired authentication sessions and clean up workspaces.

        The application lifespan owns and cancels this task. Authentication lookups
        also detect expiration; idle expired sessions may remain until this sweep.
        """

        while True:
            await asyncio.sleep(CLEANUP_INTERVAL)
            await self.remove_expired_sessions()

    async def close(self) -> None:
        """Reject future logins, invalidate remaining sessions, and await owned cleanup.

        Includes cleanup started earlier by cancelled requests or the periodic loop.
        Waits for all tracked tasks on normal shutdown; cleanup failures are logged.
        Does not wait for equity workers to terminate. The lifespan shuts down the
        shared equity executor afterwards.
        """

        self._closed = True
        for token in list(self._sessions):
            self._start_removal(token)

        # Include cleanup started by cancelled requests or the cleanup loop.
        await asyncio.gather(
            *(asyncio.shield(task) for task in list(self._cleanup_tasks)),
            return_exceptions=True,
        )
