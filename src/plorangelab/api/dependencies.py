"""Provide FastAPI dependencies and session access guards.

Resolves analysis sessions and authenticated user identities, supplies
request-scoped database sessions and the shared password executor,
validates player slot indices, and enforces authentication rate limits.

Mutation guards prevent changes to analysis session state while an
equity calculation is pending or running.
"""

from collections.abc import AsyncGenerator, Generator
from contextlib import contextmanager
from math import ceil
from typing import Annotated
from uuid import UUID

from fastapi import Cookie, Depends, HTTPException, Path, Request
from sqlalchemy.ext.asyncio import AsyncSession

from plorangelab.services.auth_session_manager import AuthSessionManager
from plorangelab.services.password_executor import PasswordExecutor
from plorangelab.services.rate_limiter import RateLimiter
from plorangelab.services.session_manager import Session, SessionManager

from .schemas import LoginRequest

PlayerId = Annotated[int, Path(ge=0, le=5)]


def get_session_manager(request: Request) -> SessionManager:
    """Retrieve the shared SessionManager from the FastAPI application state."""

    return request.app.state.session_manager


SessionManagerDep = Annotated[
    SessionManager,
    Depends(get_session_manager),
]


def get_session(
    session_id: str,
    session_manager: SessionManagerDep,
) -> Session:
    """Resolve an active session or raise HTTP 404.

    Retrieves the session through SessionManager, which checks
    expiration and refreshes its last activity timestamp.

    Args:
        session_id: Session identifier from the request path.
        session_manager: Application's shared session manager.

    Returns:
        Active Session instance.

    Raises:
        HTTPException: 404 if the session is missing or expired.
    """

    session = session_manager.get_session(session_id)

    if session is None:
        raise HTTPException(
            status_code=404,
            detail="Session not found or expired",
        )

    return session


SessionDep = Annotated[Session, Depends(get_session)]


@contextmanager
def locked_session(session: Session) -> Generator[None]:
    """Hold a session's lock while accessing its mutable state.

    Rechecks whether the session has been closed after acquiring
    the lock, since deletion may occur after dependency resolution.

    Args:
        session: Session to protect.

    Raises:
        HTTPException: 404 if the session has been closed.

    Notes:
        The lock remains held throughout the caller's with block.
        This guard does not prohibit modifications while an equity
        calculation is running.
    """

    with session.lock:
        # The session may have been deleted after get_session()
        # returned, so validate it again while holding its lock.
        if session.closed:
            raise HTTPException(
                status_code=404,
                detail="Session not found or expired",
            )
        yield


@contextmanager
def editable_session(session: Session) -> Generator[None]:
    """Allow session mutations only when no equity job is running.

    Acquires the session lock through locked_session(), verifies
    that the session is open, and rejects modifications while
    an equity calculation is pending or executing.

    The lock remains held throughout the caller's with block.

    Args:
        session: Session whose state will be modified.

    Raises:
        HTTPException: 404 if the session has been closed.
        HTTPException: 409 if an equity calculation is unfinished.
    """

    with locked_session(session):
        if session.is_job_running():
            raise HTTPException(
                status_code=409,
                detail="Cannot modify session during equity calculation",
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


async def get_authenticated_user_id(
    auth_manager: AuthManager,
    session_token: Annotated[str | None, Cookie()] = None,
) -> UUID:
    """Resolve the authenticated user's ID from the session cookie.

    Authentication uses the in-memory session registry without querying
    the database. Expired sessions are rejected even before periodic cleanup.

    Raises:
        HTTPException: 401 if the cookie is missing or the token is invalid
            or expired.
    """

    if session_token is None:
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
        )

    user_id = auth_manager.get_user_id(session_token)

    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired authentication session",
        )

    return user_id


AuthenticatedUserId = Annotated[
    UUID,
    Depends(get_authenticated_user_id),
]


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
