from fastapi import APIRouter, HTTPException, Response, status

from plorangelab.services.auth_session_manager import SESSION_TTL
from plorangelab.services.users import (
    InvalidCredentialsError,
    UsernameAlreadyExistsError,
    login,
    register_user,
)

from ..dependencies import AuthManager, DbSession
from ..schemas import LoginRequest, RegisterUserRequest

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
