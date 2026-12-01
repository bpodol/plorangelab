"""Test the CSRF policy and its registration on the production application."""

from collections.abc import Iterator
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from plorangelab.api.middleware import csrf_protection
from plorangelab.api.routers import users as users_router
from plorangelab.services.auth_session_manager import AuthSessionManager
from plorangelab.services.password_executor import PasswordExecutor


@pytest.fixture
def endpoint_mock() -> Mock:
    return Mock()


@pytest.fixture
def csrf_client(endpoint_mock: Mock) -> Iterator[TestClient]:
    app = FastAPI()
    app.state.allowed_origins = frozenset(
        {"https://testserver", "http://localhost:5173"}
    )
    app.middleware("http")(csrf_protection)

    @app.api_route(
        "/resource",
        methods=["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE", "TRACE"],
    )
    async def resource(request: Request) -> dict[str, str]:
        endpoint_mock(request.method)
        return {"method": request.method}

    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
@pytest.mark.parametrize("origin", [None, "https://untrusted.example"])
def test_csrf_allows_safe_methods_without_trusted_origin(
    csrf_client: TestClient,
    endpoint_mock: Mock,
    method: str,
    origin: str | None,
) -> None:
    headers = {} if origin is None else {"Origin": origin}

    response = csrf_client.request(method, "/resource", headers=headers)

    assert response.status_code == 200
    endpoint_mock.assert_called_once_with(method)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("origin", ["https://testserver", "http://localhost:5173"])
def test_csrf_allows_unsafe_methods_from_trusted_origins(
    csrf_client: TestClient,
    endpoint_mock: Mock,
    method: str,
    origin: str,
) -> None:
    response = csrf_client.request(method, "/resource", headers={"Origin": origin})

    assert response.status_code == 200
    assert response.json() == {"method": method}
    endpoint_mock.assert_called_once_with(method)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "TRACE"])
@pytest.mark.parametrize("origin", [None, "https://untrusted.example"])
def test_csrf_rejects_unsafe_methods_without_trusted_origin(
    csrf_client: TestClient,
    endpoint_mock: Mock,
    method: str,
    origin: str | None,
) -> None:
    headers = {} if origin is None else {"Origin": origin}

    response = csrf_client.request(method, "/resource", headers=headers)

    assert response.status_code == 403
    assert response.json() == {"detail": "Invalid request origin"}
    endpoint_mock.assert_not_called()


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "null",
        "*",
        "http://testserver",
        "https://testserver:8443",
        "https://testserver.untrusted.example",
        "https://testserver/",
        "https://testserver https://untrusted.example",
    ],
)
def test_csrf_requires_exact_origin_match(
    csrf_client: TestClient,
    endpoint_mock: Mock,
    origin: str,
) -> None:
    response = csrf_client.post("/resource", headers={"Origin": origin})

    assert response.status_code == 403
    assert response.json() == {"detail": "Invalid request origin"}
    endpoint_mock.assert_not_called()


def test_csrf_does_not_accept_referer_as_origin(
    csrf_client: TestClient,
    endpoint_mock: Mock,
) -> None:
    response = csrf_client.post(
        "/resource", headers={"Referer": "https://testserver/page"}
    )

    assert response.status_code == 403
    endpoint_mock.assert_not_called()


@pytest.mark.parametrize("origin", [None, "https://untrusted.example"])
def test_application_rejects_login_before_service_execution(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    origin: str | None,
) -> None:
    login_mock = AsyncMock(return_value="unused_token")
    monkeypatch.setattr(users_router, "login", login_mock)
    if origin is None:
        client.headers.pop("origin", None)
    else:
        client.headers["Origin"] = origin

    response = client.post(
        "/api/users/login",
        json={"username": "valid_user", "password": "example_password"},
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "Invalid request origin"}
    assert "set-cookie" not in response.headers
    login_mock.assert_not_called()


def test_application_csrf_rejection_preserves_authenticated_session(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid4()

    async def login(
        session: AsyncSession,
        manager: AuthSessionManager,
        username: str,
        password: str,
        password_executor: PasswordExecutor,
    ) -> str:
        return manager.create_session(user_id)

    monkeypatch.setattr(users_router, "login", login)
    response = client.post(
        "/api/users/login",
        json={"username": "valid_user", "password": "example_password"},
    )
    assert response.status_code == 200
    token = response.cookies["session_token"]
    assert client.get("/api/users/me").json() == {"user_id": str(user_id)}

    # Force the cookie onto the forged request to test the CSRF defense itself.
    rejected = client.post(
        "/api/users/logout",
        headers={
            "Origin": "https://untrusted.example",
            "Cookie": f"session_token={token}",
        },
    )

    assert rejected.status_code == 403
    assert rejected.json() == {"detail": "Invalid request origin"}
    assert "set-cookie" not in rejected.headers
    assert client.cookies["session_token"] == token
    assert client.get("/api/users/me").json() == {"user_id": str(user_id)}

    accepted = client.post("/api/users/logout")
    assert accepted.status_code == 204
    assert client.get("/api/users/me").status_code == 401
