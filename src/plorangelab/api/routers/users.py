from typing import Annotated

from fastapi import APIRouter, Cookie, HTTPException, Response, status

from plorangelab.services.auth_session_manager import SESSION_TTL
from plorangelab.services.users import (
    InvalidCredentialsError,
    UsernameAlreadyExistsError,
    login,
    register_user,
)

from ..dependencies import AuthenticatedUserId, AuthManager, DbSession
from ..schemas import CurrentUserResponse, LoginRequest, RegisterUserRequest

router = APIRouter(
    prefix="/api/users",
    tags=["users"],
)


@router.post("", status_code=status.HTTP_201_CREATED, response_class=Response)
async def create_user(db_session: DbSession, request: RegisterUserRequest) -> Response:
    try:
        await register_user(
            db_session, request.username, request.password.get_secret_value()
        )
    except UsernameAlreadyExistsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username already exists",
        ) from exc

    return Response(status_code=status.HTTP_201_CREATED)


@router.post("/login", status_code=status.HTTP_200_OK, response_class=Response)
async def login_user(
    db_session: DbSession,
    auth_manager: AuthManager,
    request: LoginRequest,
) -> Response:
    try:
        token = await login(
            db_session,
            auth_manager,
            request.username,
            request.password.get_secret_value(),
        )
    except InvalidCredentialsError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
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
    return CurrentUserResponse(user_id=user_id)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def logout_user(
    auth_manager: AuthManager,
    session_token: Annotated[str | None, Cookie()] = None,
) -> Response:
    if session_token is not None:
        auth_manager.revoke_session(session_token)

    response = Response(status_code=status.HTTP_204_NO_CONTENT)

    response.delete_cookie(
        key="session_token",
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )

    return response
