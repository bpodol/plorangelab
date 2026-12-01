from datetime import timedelta
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy.ext.asyncio import AsyncSession

from plorangelab.api.routers import users as users_router
from plorangelab.db import User
from plorangelab.services import auth_session_manager as auth_session_module
from plorangelab.services.auth_session_manager import SESSION_TTL, AuthSessionManager
from plorangelab.services.password_executor import (
    PasswordExecutor,
    PasswordExecutorFullError,
)
from plorangelab.services.users import (
    InvalidCredentialsError,
    UsernameAlreadyExistsError,
)


@pytest.fixture
def register_user_mock(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncMock:
    mock = AsyncMock(
        return_value=User(
            username="test_user",
            password_hash="sensitive_password_hash",
        )
    )
    monkeypatch.setattr(users_router, "register_user", mock)
    return mock


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("Test_User123", "example_password"),
        ("Ab1", " Abc123 "),
        ("A" * 32, "x" * 128),
        ("unicode_user", "парольContraseña🔐"),
    ],
)
def test_register_user_returns_empty_created_response(
    client: TestClient,
    register_user_mock: AsyncMock,
    username: str,
    password: str,
) -> None:
    response = client.post(
        "/api/users",
        json={
            "username": username,
            "password": password,
        },
    )

    assert response.status_code == 201
    assert response.content == b""

    register_user_mock.assert_awaited_once()

    (session, actual_username, actual_password, executor) = (
        register_user_mock.await_args.args
    )

    assert isinstance(session, AsyncSession)
    assert actual_username == username
    assert actual_password == password
    assert isinstance(executor, PasswordExecutor)
    assert executor is client.app.state.password_executor


def test_register_user_returns_conflict_for_existing_username(
    client: TestClient,
    register_user_mock: AsyncMock,
) -> None:
    register_user_mock.side_effect = UsernameAlreadyExistsError("existing_user")

    response = client.post(
        "/api/users",
        json={
            "username": "existing_user",
            "password": "example_password",
        },
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Username already exists",
    }

    register_user_mock.assert_awaited_once()


@pytest.mark.parametrize(
    "username",
    [
        "",
        "ab",
        "a" * 33,
        "user name",
        " user",
        "user ",
        "user-name",
        "user.name",
        "user@name",
        "user\n",
        "пользователь",
        None,
        123,
        True,
        [],
        {},
    ],
)
def test_register_user_rejects_invalid_username(
    client: TestClient,
    register_user_mock: AsyncMock,
    username: object,
) -> None:
    response = client.post(
        "/api/users",
        json={
            "username": username,
            "password": "sensitive_password_123",
        },
    )

    assert response.status_code == 422

    errors = response.json()["detail"]

    assert any(error["loc"] == ["body", "username"] for error in errors)
    assert all(set(error) == {"type", "loc", "msg"} for error in errors)
    assert "sensitive_password_123" not in response.text

    register_user_mock.assert_not_called()


@pytest.mark.parametrize(
    "password",
    [
        "",
        "x" * 7,
        "x" * 129,
        None,
        12345678,
        True,
        [],
        {},
    ],
)
def test_register_user_rejects_invalid_password(
    client: TestClient,
    register_user_mock: AsyncMock,
    password: object,
) -> None:
    response = client.post(
        "/api/users",
        json={
            "username": "valid_user",
            "password": password,
        },
    )

    assert response.status_code == 422

    errors = response.json()["detail"]

    assert any(error["loc"] == ["body", "password"] for error in errors)
    assert all(set(error) == {"type", "loc", "msg"} for error in errors)

    register_user_mock.assert_not_called()


@pytest.mark.parametrize(
    ("payload", "missing_fields"),
    [
        (
            {"username": "valid_user"},
            {"password"},
        ),
        (
            {"password": "sensitive_password_123"},
            {"username"},
        ),
        (
            {},
            {"username", "password"},
        ),
    ],
)
def test_register_user_rejects_missing_fields(
    client: TestClient,
    register_user_mock: AsyncMock,
    payload: dict[str, str],
    missing_fields: set[str],
) -> None:
    response = client.post("/api/users", json=payload)

    assert response.status_code == 422

    errors = response.json()["detail"]

    actual_missing_fields = {
        error["loc"][-1] for error in errors if error["type"] == "missing"
    }

    assert actual_missing_fields == missing_fields
    assert all(set(error) == {"type", "loc", "msg"} for error in errors)
    assert "sensitive_password_123" not in response.text

    register_user_mock.assert_not_called()


@pytest.mark.parametrize(
    "password",
    [
        "pW!42",
        "sensitive_password_" * 10,
    ],
)
def test_registration_validation_errors_do_not_expose_password(
    client: TestClient,
    register_user_mock: AsyncMock,
    password: str,
) -> None:
    response = client.post(
        "/api/users",
        json={
            "username": "valid_user",
            "password": password,
        },
    )

    assert response.status_code == 422
    assert password not in response.text

    errors = response.json()["detail"]

    assert errors
    assert all(set(error) == {"type", "loc", "msg"} for error in errors)

    register_user_mock.assert_not_called()


def test_register_user_rejects_invalid_body_without_exposing_input(
    client: TestClient,
    register_user_mock: AsyncMock,
) -> None:
    password = "sensitive_password_123"

    response = client.post(
        "/api/users",
        json=[
            {
                "username": "valid_user",
                "password": password,
            }
        ],
    )

    assert response.status_code == 422
    assert password not in response.text

    errors = response.json()["detail"]

    assert errors
    assert all(set(error) == {"type", "loc", "msg"} for error in errors)

    register_user_mock.assert_not_called()


def test_register_user_rejects_malformed_json(
    client: TestClient,
    register_user_mock: AsyncMock,
) -> None:
    password = "sensitive_password_123"

    response = client.post(
        "/api/users",
        content=(f'{{"username": "valid_user", "password": "{password}"'),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert password not in response.text

    errors = response.json()["detail"]

    assert any(error["type"] == "json_invalid" for error in errors)
    assert all(set(error) == {"type", "loc", "msg"} for error in errors)

    register_user_mock.assert_not_called()


def test_register_user_propagates_unexpected_service_error(
    client: TestClient,
    register_user_mock: AsyncMock,
) -> None:
    error = RuntimeError("Unexpected registration failure")
    register_user_mock.side_effect = error

    with pytest.raises(RuntimeError) as exc_info:
        client.post(
            "/api/users",
            json={
                "username": "valid_user",
                "password": "example_password",
            },
        )

    assert exc_info.value is error

    register_user_mock.assert_awaited_once()


@pytest.fixture
def login_mock(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value="test_session_token_123")
    monkeypatch.setattr(users_router, "login", mock)
    return mock


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("MixedCase_User123", "example_password"),
        ("Ab1", "x"),
        ("valid_user", "x" * 7),
        ("A" * 32, "x" * 128),
        ("valid_user", " Abc123 "),
        ("unicode_user", "парольContraseña🔐"),
    ],
)
def test_login_returns_empty_response_with_secure_session_cookie(
    client: TestClient,
    login_mock: AsyncMock,
    username: str,
    password: str,
) -> None:
    response = client.post(
        "/api/users/login",
        json={"username": username, "password": password},
    )

    assert response.status_code == 200
    assert response.content == b""

    login_mock.assert_awaited_once()
    (session, manager, actual_username, actual_password, executor) = (
        login_mock.await_args.args
    )
    assert isinstance(session, AsyncSession)
    assert isinstance(manager, AuthSessionManager)
    assert manager is client.app.state.auth_manager
    assert actual_username == username
    assert actual_password == password
    assert isinstance(executor, PasswordExecutor)
    assert executor is client.app.state.password_executor

    cookie_headers = response.headers.get_list("set-cookie")
    assert len(cookie_headers) == 1
    cookies = SimpleCookie()
    cookies.load(cookie_headers[0])
    assert set(cookies) == {"session_token"}
    cookie = cookies["session_token"]

    assert cookie.value == login_mock.return_value
    assert cookie["httponly"] is True
    assert cookie["secure"] is True
    assert cookie["samesite"].lower() == "lax"
    assert cookie["path"] == "/"
    assert cookie["domain"] == ""
    assert int(cookie["max-age"]) == int(SESSION_TTL.total_seconds())


def test_login_returns_unauthorized_without_setting_cookie(
    client: TestClient,
    login_mock: AsyncMock,
) -> None:
    password = "sensitive_password_123"
    login_mock.side_effect = InvalidCredentialsError(password)

    response = client.post(
        "/api/users/login",
        json={"username": "valid_user", "password": password},
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid username or password"}
    assert "set-cookie" not in response.headers
    assert password not in response.text
    login_mock.assert_awaited_once()


@pytest.mark.parametrize(
    "username",
    [
        "",
        "ab",
        "a" * 33,
        "user name",
        " user",
        "user ",
        "user-name",
        "user.name",
        "user@name",
        "user\n",
        "пользователь",
        None,
        123,
        True,
        [],
        {},
    ],
)
def test_login_rejects_invalid_username(
    client: TestClient,
    login_mock: AsyncMock,
    username: object,
) -> None:
    password = "sensitive_password_123"
    response = client.post(
        "/api/users/login",
        json={"username": username, "password": password},
    )

    assert response.status_code == 422
    errors = response.json()["detail"]
    assert any(error["loc"] == ["body", "username"] for error in errors)
    assert all(set(error) == {"type", "loc", "msg"} for error in errors)
    assert password not in response.text
    assert "set-cookie" not in response.headers
    login_mock.assert_not_called()


@pytest.mark.parametrize(
    "password",
    ["", "x" * 129, "sensitive_password_" * 10, None, 12345678, True, [], {}],
)
def test_login_rejects_invalid_password(
    client: TestClient,
    login_mock: AsyncMock,
    password: object,
) -> None:
    response = client.post(
        "/api/users/login",
        json={"username": "valid_user", "password": password},
    )

    assert response.status_code == 422
    errors = response.json()["detail"]
    assert any(error["loc"] == ["body", "password"] for error in errors)
    assert all(set(error) == {"type", "loc", "msg"} for error in errors)
    if isinstance(password, str) and password:
        assert password not in response.text
    assert "set-cookie" not in response.headers
    login_mock.assert_not_called()


@pytest.mark.parametrize(
    ("payload", "missing_fields"),
    [
        ({"username": "valid_user"}, {"password"}),
        ({"password": "sensitive_password_123"}, {"username"}),
        ({}, {"username", "password"}),
    ],
)
def test_login_rejects_missing_fields(
    client: TestClient,
    login_mock: AsyncMock,
    payload: dict[str, str],
    missing_fields: set[str],
) -> None:
    response = client.post("/api/users/login", json=payload)

    assert response.status_code == 422
    errors = response.json()["detail"]
    actual_missing_fields = {
        error["loc"][-1] for error in errors if error["type"] == "missing"
    }
    assert actual_missing_fields == missing_fields
    assert all(set(error) == {"type", "loc", "msg"} for error in errors)
    assert "sensitive_password_123" not in response.text
    assert "set-cookie" not in response.headers
    login_mock.assert_not_called()


def test_login_rejects_invalid_body_without_exposing_password(
    client: TestClient,
    login_mock: AsyncMock,
) -> None:
    password = "sensitive_password_123"
    response = client.post(
        "/api/users/login",
        json=[{"username": "valid_user", "password": password}],
    )

    assert response.status_code == 422
    errors = response.json()["detail"]
    assert errors
    assert all(set(error) == {"type", "loc", "msg"} for error in errors)
    assert password not in response.text
    assert "set-cookie" not in response.headers
    login_mock.assert_not_called()


def test_login_rejects_malformed_json_without_exposing_password(
    client: TestClient,
    login_mock: AsyncMock,
) -> None:
    password = "sensitive_password_123"
    response = client.post(
        "/api/users/login",
        content=f'{{"username": "valid_user", "password": "{password}"',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    errors = response.json()["detail"]
    assert any(error["type"] == "json_invalid" for error in errors)
    assert all(set(error) == {"type", "loc", "msg"} for error in errors)
    assert password not in response.text
    assert "set-cookie" not in response.headers
    login_mock.assert_not_called()


def test_login_propagates_unexpected_service_error(
    client: TestClient,
    login_mock: AsyncMock,
) -> None:
    error = RuntimeError("Unexpected login failure")
    login_mock.side_effect = error

    with pytest.raises(RuntimeError) as exc_info:
        client.post(
            "/api/users/login",
            json={"username": "valid_user", "password": "example_password"},
        )

    assert exc_info.value is error
    login_mock.assert_awaited_once()


def _login_as(client: TestClient, login_mock: AsyncMock, user_id: UUID) -> str:
    """Create a real auth session through the login endpoint without a database."""

    async def create_session(
        session: AsyncSession,
        manager: AuthSessionManager,
        username: str,
        password: str,
        password_executor: PasswordExecutor,
    ) -> str:
        return manager.create_session(user_id)

    login_mock.side_effect = create_session
    response = client.post(
        "/api/users/login",
        json={"username": "valid_user", "password": "example_password"},
    )
    assert response.status_code == 200
    return response.cookies["session_token"]


def _assert_logout_response(response: Response) -> None:
    assert response.status_code == 204
    assert response.content == b""

    headers = response.headers.get_list("set-cookie")
    assert len(headers) == 1
    cookies = SimpleCookie()
    cookies.load(headers[0])
    assert set(cookies) == {"session_token"}
    cookie = cookies["session_token"]
    assert cookie.value == ""
    assert cookie["max-age"] == "0"
    assert cookie["path"] == "/"
    assert cookie["domain"] == ""
    assert cookie["httponly"] is True
    assert cookie["secure"] is True
    assert cookie["samesite"].lower() == "lax"


def test_me_returns_authenticated_user_id(
    client: TestClient,
    login_mock: AsyncMock,
) -> None:
    user_id = uuid4()
    _login_as(client, login_mock, user_id)

    response = client.get("/api/users/me")

    assert response.status_code == 200
    assert response.json() == {"user_id": str(user_id)}


def test_me_requires_session_cookie(client: TestClient) -> None:
    response = client.get("/api/users/me")

    assert response.status_code == 401
    assert response.json() == {"detail": "Authentication required"}


@pytest.mark.parametrize("token", ["unknown_session_token", ""])
def test_me_rejects_invalid_session_cookie(client: TestClient, token: str) -> None:
    response = client.get(
        "/api/users/me",
        headers={"Cookie": f"session_token={token}"},
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or expired authentication session"}


def test_me_rejects_expired_session(
    client: TestClient,
    login_mock: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(auth_session_module, "SESSION_TTL", timedelta(seconds=-1))
    token = _login_as(client, login_mock, uuid4())

    response = client.get(
        "/api/users/me",
        headers={"Cookie": f"session_token={token}"},
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or expired authentication session"}


def test_logout_revokes_session_and_deletes_cookie(
    client: TestClient,
    login_mock: AsyncMock,
) -> None:
    user_id = uuid4()
    token = _login_as(client, login_mock, user_id)
    assert client.get("/api/users/me").json() == {
        "user_id": str(user_id),
    }

    response = client.post("/api/users/logout")

    _assert_logout_response(response)
    assert "session_token" not in client.cookies

    # A copied token must also stop working, not just disappear from the browser.
    replay = client.get(
        "/api/users/me",
        headers={"Cookie": f"session_token={token}"},
    )
    assert replay.status_code == 401
    assert replay.json() == {"detail": "Invalid or expired authentication session"}

    unauthenticated = client.get("/api/users/me")
    assert unauthenticated.status_code == 401
    assert unauthenticated.json() == {"detail": "Authentication required"}


def test_logout_only_revokes_current_session(
    client: TestClient,
    login_mock: AsyncMock,
) -> None:
    user_id = uuid4()
    first_token = _login_as(client, login_mock, user_id)
    second_token = _login_as(client, login_mock, user_id)
    assert first_token != second_token

    response = client.post(
        "/api/users/logout",
        headers={"Cookie": f"session_token={first_token}"},
    )
    _assert_logout_response(response)

    first_session = client.get(
        "/api/users/me",
        headers={"Cookie": f"session_token={first_token}"},
    )
    second_session = client.get(
        "/api/users/me",
        headers={"Cookie": f"session_token={second_token}"},
    )

    assert first_session.status_code == 401
    assert second_session.status_code == 200
    assert second_session.json() == {"user_id": str(user_id)}


@pytest.mark.parametrize("token", [None, "unknown_session_token", ""])
def test_logout_succeeds_without_valid_session(
    client: TestClient,
    token: str | None,
) -> None:
    headers = {} if token is None else {"Cookie": f"session_token={token}"}

    response = client.post("/api/users/logout", headers=headers)

    _assert_logout_response(response)


def test_logout_succeeds_for_expired_session(
    client: TestClient,
    login_mock: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(auth_session_module, "SESSION_TTL", timedelta(seconds=-1))
    token = _login_as(client, login_mock, uuid4())

    response = client.post(
        "/api/users/logout",
        headers={"Cookie": f"session_token={token}"},
    )

    _assert_logout_response(response)
    assert "session_token" not in client.cookies


def test_logout_is_idempotent(client: TestClient, login_mock: AsyncMock) -> None:
    token = _login_as(client, login_mock, uuid4())
    headers = {"Cookie": f"session_token={token}"}

    first = client.post("/api/users/logout", headers=headers)
    second = client.post("/api/users/logout", headers=headers)
    third = client.post("/api/users/logout")

    for response in (first, second, third):
        _assert_logout_response(response)


def test_register_user_returns_service_unavailable_when_executor_is_full(
    client: TestClient,
    register_user_mock: AsyncMock,
) -> None:
    register_user_mock.side_effect = PasswordExecutorFullError()
    response = client.post(
        "/api/users",
        json={"username": "valid_user", "password": "example_password"},
    )

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Authentication service temporarily unavailable",
    }
    assert "set-cookie" not in response.headers
    register_user_mock.assert_awaited_once()


def test_login_returns_service_unavailable_without_cookie_when_executor_is_full(
    client: TestClient,
    login_mock: AsyncMock,
) -> None:
    login_mock.side_effect = PasswordExecutorFullError()
    response = client.post(
        "/api/users/login",
        json={"username": "valid_user", "password": "example_password"},
    )

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Authentication service temporarily unavailable",
    }
    assert "set-cookie" not in response.headers
    login_mock.assert_awaited_once()
