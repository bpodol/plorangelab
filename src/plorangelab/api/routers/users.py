"""Expose user registration, cookie-based authentication, and logout routes."""

from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, HTTPException, Response, status

from plorangelab.services.auth_session_manager import SESSION_TTL
from plorangelab.services.password_executor import PasswordExecutorFullError
from plorangelab.services.users import (
    InvalidCredentialsError,
    UsernameAlreadyExistsError,
    login,
    register_user,
)

from ..dependencies import (
    AuthenticatedUserId,
    AuthManager,
    DbSession,
    PasswordExecutorDep,
    enforce_login_rate_limit,
    enforce_registration_rate_limit,
)
from ..schemas import CurrentUserResponse, LoginRequest, RegisterUserRequest

router = APIRouter(
    prefix="/api/users",
    tags=["users"],
)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_class=Response,
    dependencies=[Depends(enforce_registration_rate_limit)],
)
async def create_user(
    db_session: DbSession,
    request: RegisterUserRequest,
    password_executor: PasswordExecutorDep,
) -> Response:
    """Register a user and return HTTP 201 with an empty body.

    Returns HTTP 409 if the username is already registered, HTTP 429 with
    Retry-After if the per-IP registration limit is exceeded, or HTTP 503
    if the shared password executor is full. Registration does not create
    an authentication session.
    """

    try:
        await register_user(
            db_session,
            request.username,
            request.password.get_secret_value(),
            password_executor,
        )
    except UsernameAlreadyExistsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username already exists",
        ) from exc

    except PasswordExecutorFullError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service temporarily unavailable",
        ) from exc

    return Response(status_code=status.HTTP_201_CREATED)


@router.post(
    "/login",
    status_code=status.HTTP_200_OK,
    response_class=Response,
    dependencies=[Depends(enforce_login_rate_limit)],
)
async def login_user(
    db_session: DbSession,
    auth_manager: AuthManager,
    request: LoginRequest,
    password_executor: PasswordExecutorDep,
) -> Response:
    """Authenticate a user and issue a session cookie.

    A successful login creates an independent, initially empty workspace manager.

    Success returns HTTP 200 with an empty body and a Secure, HttpOnly,
    SameSite=Lax cookie. Invalid credentials return HTTP 401.
    Exceeding either the IP or normalized username rate limit returns
    HTTP 429 with a Retry-After header. A full password executor returns
    HTTP 503 without issuing a session cookie.
    """

    try:
        token = await login(
            db_session,
            auth_manager,
            request.username,
            request.password.get_secret_value(),
            password_executor,
        )
    except InvalidCredentialsError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        ) from exc

    except PasswordExecutorFullError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service temporarily unavailable",
        ) from exc

    response = Response(status_code=status.HTTP_200_OK)

    response.set_cookie(
        key="session_token",
        value=token,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=int(SESSION_TTL.total_seconds()),
        path="/",
    )

    return response


@router.get("/me", response_model=CurrentUserResponse)
async def get_current_user(
    user_id: AuthenticatedUserId,
) -> CurrentUserResponse:
    """Return the authenticated user's ID.

    Missing, invalid, or expired authentication sessions return HTTP 401.
    """

    return CurrentUserResponse(user_id=user_id)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def logout_user(
    auth_manager: AuthManager,
    session_token: Annotated[str | None, Cookie()] = None,
) -> Response:
    """Revoke the presented authentication token and delete its cookie.

    Invalidate all owned workspaces and await their cleanup, including requests
    for cooperative cancellation of unfinished equity jobs. Revocation wakes
    active SSE streams. Other logins are unaffected.

    Returns HTTP 204 for missing or unknown tokens, or successful revocation.
    Cleanup errors may propagate before the cookie deletion response is sent.
    """

    if session_token is not None:
        await auth_manager.revoke_session(session_token)

    response = Response(status_code=status.HTTP_204_NO_CONTENT)

    response.delete_cookie(
        key="session_token",
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )

    return response
