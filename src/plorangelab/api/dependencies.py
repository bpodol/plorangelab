"""Provide FastAPI dependencies and workspace access guards.

Resolve authenticated identities and their owned workspaces, supply request-
scoped database sessions and shared password processing, validate player
slots, and enforce authentication rate limits. Workspace mutation guards
reject changes while equity jobs are unfinished.
"""

from collections.abc import AsyncGenerator, Generator
from contextlib import contextmanager
from math import ceil
from typing import Annotated
from uuid import UUID

from fastapi import Cookie, Depends, HTTPException, Path, Request
from sqlalchemy.ext.asyncio import AsyncSession

from plorangelab.services.auth_session_manager import AuthSession, AuthSessionManager
from plorangelab.services.password_executor import PasswordExecutor
from plorangelab.services.rate_limiter import RateLimiter
from plorangelab.services.workspace_manager import Workspace, WorkspaceManager

from .schemas import LoginRequest

PlayerId = Annotated[int, Path(ge=0, le=5)]


@contextmanager
def locked_workspace(workspace: Workspace) -> Generator[None]:
    """Hold the workspace lock while accessing mutable state.

    Recheck individual closure and owner invalidation after acquiring the lock,
    since dependency resolution does not guarantee the workspace remains open.

    Raises:
        HTTPException: 404 if the workspace or its owner is closed.

    Notes:
        The lock is held throughout the caller's with block. This guard does
        not reject unfinished equity jobs. Use editable_workspace for mutations
        that must not overlap a calculation.
    """

    with workspace.lock:
        # The workspace may have been deleted after get_workspace()
        # returned, so validate it again while holding its lock.
        if workspace.closed or workspace.owner_closed.is_set():
            raise HTTPException(
                status_code=404,
                detail="Workspace not found or expired",
            )
        yield


@contextmanager
def editable_workspace(workspace: Workspace) -> Generator[None]:
    """Allow workspace mutations only when no equity job is unfinished.

    Acquires the lock through locked_workspace() and holds it throughout the
    caller's with block.

    Raises:
        HTTPException: 404 if the workspace or its owner is closed.
        HTTPException: 409 if an equity job is pending or executing.
    """

    with locked_workspace(workspace):
        if workspace.is_job_running():
            raise HTTPException(
                status_code=409,
                detail="Cannot modify workspace during equity calculation",
            )
        yield


async def get_db_session(
    request: Request,
) -> AsyncGenerator[AsyncSession]:
    """Yield a request-scoped database session and close it on exit.

    Transaction boundaries are managed by the caller, not this dependency.
    """

    factory = request.app.state.db_session_factory

    async with factory() as session:
        yield session


DbSession = Annotated[AsyncSession, Depends(get_db_session)]


def get_auth_manager(request: Request) -> AuthSessionManager:
    """Retrieve the shared authentication session manager."""

    return request.app.state.auth_manager


AuthManager = Annotated[
    AuthSessionManager,
    Depends(get_auth_manager),
]


async def get_auth_session(
    auth_manager: AuthManager,
    session_token: Annotated[str | None, Cookie()] = None,
) -> AuthSession:
    """Resolve the authenticated session from its cookie on the event loop.

    The in-memory registry validates the token and rejects expired sessions.

    Raises:
        HTTPException: 401 if the cookie is missing or its token is invalid
            or expired.
    """

    if session_token is None:
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
        )

    session = await auth_manager.get_session(session_token)

    if session is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired authentication session",
        )

    return session


AuthSessionDep = Annotated[AuthSession, Depends(get_auth_session)]


async def get_authenticated_user_id(session: AuthSessionDep) -> UUID:
    """Return the user ID from the validated authentication session."""

    return session.user_id


AuthenticatedUserId = Annotated[UUID, Depends(get_authenticated_user_id)]


def get_workspace_manager(session: AuthSessionDep) -> WorkspaceManager:
    """Return the workspace manager owned by the authenticated login."""

    return session.workspace_manager


WorkspaceManagerDep = Annotated[WorkspaceManager, Depends(get_workspace_manager)]


def get_workspace(
    workspace_id: str, workspace_manager: WorkspaceManagerDep
) -> Workspace:
    """Resolve a workspace only within the authenticated login's registry.

    The session_id argument retains the existing HTTP path parameter name.
    This synchronous dependency runs in FastAPI's worker thread pool.

    Raises:
        HTTPException: 404 if the workspace is unknown, closed or expired.
    """

    workspace = workspace_manager.get_workspace(workspace_id)

    if workspace is None:
        raise HTTPException(
            status_code=404,
            detail="Workspace not found or expired",
        )

    return workspace


WorkspaceDep = Annotated[Workspace, Depends(get_workspace)]


def get_client_ip(request: Request) -> str:
    """Resolve the client address provided by the ASGI server.

    Forwarded headers are not parsed here. Deployments behind a reverse
    proxy must configure trusted proxy handling at the server boundary.

    Raises:
        HTTPException: 400 if client address information is unavailable.
    """

    if request.client is None:
        raise HTTPException(
            status_code=400,
            detail="Unable to identify client",
        )

    return request.client.host


def enforce_rate_limit(limiter: RateLimiter, key: str) -> None:
    """Consume one token or reject the request.

    Raises:
        HTTPException: 429 if the bucket lacks a token, with Retry-After
            specifying the estimated wait in whole seconds, rounded up.
    """

    allowed, retry_after = limiter.try_acquire(key)

    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many requests",
            headers={"Retry-After": str(ceil(retry_after))},
        )


async def enforce_registration_rate_limit(
    request: Request,
) -> None:
    """Enforce the registration limit per client IP before service execution.

    Admitted attempts consume a token regardless of registration outcome.
    Runs on the event loop that owns the shared limiter.
    """

    ip = get_client_ip(request)

    enforce_rate_limit(
        request.app.state.registration_limiter,
        ip,
    )


async def enforce_login_rate_limit(
    http_request: Request,
    request: LoginRequest,
) -> None:
    """Enforce login limits per client IP and normalized username.

    Check the IP bucket first, then the lowercase username bucket.
    An IP rejection leaves the username bucket untouched. A username
    rejection does not refund the IP token.

    Admitted attempts consume tokens regardless of authentication outcome.
    Runs on the event loop that owns the shared limiters.
    """

    ip = get_client_ip(http_request)

    enforce_rate_limit(
        http_request.app.state.login_ip_limiter,
        ip,
    )

    enforce_rate_limit(
        http_request.app.state.login_username_limiter,
        request.username.lower(),
    )


def get_password_executor(request: Request) -> PasswordExecutor:
    """Retrieve the shared executor for password hashing and verification."""

    return request.app.state.password_executor


PasswordExecutorDep = Annotated[PasswordExecutor, Depends(get_password_executor)]
