"""Verify authentication rate limiting through the production HTTP routes."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from httpx import Response

from plorangelab.api import dependencies
from plorangelab.api.dependencies import get_client_ip
from plorangelab.api.routers import users as users_router
from plorangelab.services.users import InvalidCredentialsError


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(client: TestClient) -> FakeClock:
    # Preserve the production capacities and refill rates; freeze time only.
    clock = FakeClock()
    for name in (
        "registration_limiter",
        "login_ip_limiter",
        "login_username_limiter",
    ):
        limiter = getattr(client.app.state, name)
        limiter._clock = clock
    return clock


@pytest.fixture
def register_mock(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock()
    monkeypatch.setattr(users_router, "register_user", mock)
    return mock


@pytest.fixture
def login_mock(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value="test_token")
    monkeypatch.setattr(users_router, "login", mock)
    return mock


def login(client: TestClient, username: str = "valid_user") -> Response:
    return client.post(
        "/api/users/login", json={"username": username, "password": "password123"}
    )


def register(client: TestClient) -> Response:
    return client.post(
        "/api/users", json={"username": "valid_user", "password": "password123"}
    )


def assert_limited(response: Response, retry_after: int) -> None:
    assert response.status_code == 429
    assert response.json() == {"detail": "Too many requests"}
    assert response.headers["Retry-After"] == str(retry_after)
    assert "set-cookie" not in response.headers


def test_registration_limit_and_recovery(
    client: TestClient, clock: FakeClock, register_mock: AsyncMock
) -> None:
    for _ in range(3):
        assert register(client).status_code == 201
    assert_limited(register(client), 60)
    clock.now += 59.5
    assert_limited(register(client), 1)
    assert register_mock.await_count == 3
    clock.now += 0.5
    assert register(client).status_code == 201
    assert register_mock.await_count == 4


def test_login_ip_limit_and_recovery(
    client: TestClient, clock: FakeClock, login_mock: AsyncMock
) -> None:
    for i in range(10):
        assert login(client, f"user_{i}").status_code == 200
    assert_limited(login(client, "fresh_user"), 12)
    assert login_mock.await_count == 10
    # A request denied by the IP limiter must not allocate a username bucket.
    assert "fresh_user" not in client.app.state.login_username_limiter._buckets
    clock.now += 12
    assert login(client, "fresh_user").status_code == 200
    assert login_mock.await_count == 11


def test_username_limit_is_case_insensitive_and_counts_failed_attempts(
    client: TestClient, clock: FakeClock, login_mock: AsyncMock
) -> None:
    login_mock.side_effect = InvalidCredentialsError()
    for username in ("Alice", "ALICE", "alice", "aLiCe", "ALIce"):
        assert login(client, username).status_code == 401
    assert_limited(login(client, "alice"), 60)
    assert login_mock.await_count == 5
    # Another username still has capacity.
    assert login(client, "other_user").status_code == 401
    clock.now += 60
    assert login(client, "Alice").status_code == 401
    assert login_mock.await_count == 7


def test_username_rejection_still_consumes_ip_capacity(
    client: TestClient, clock: FakeClock, login_mock: AsyncMock
) -> None:
    for _ in range(5):
        assert login(client).status_code == 200
    for _ in range(5):
        assert_limited(login(client), 60)
    assert_limited(login(client, "other_user"), 12)
    assert login_mock.await_count == 5


def test_registration_and_login_have_independent_ip_limits(
    client: TestClient,
    clock: FakeClock,
    register_mock: AsyncMock,
    login_mock: AsyncMock,
) -> None:
    for _ in range(3):
        assert register(client).status_code == 201
    assert_limited(register(client), 60)
    assert login(client).status_code == 200
    assert login_mock.await_count == 1


def test_ip_limits_are_independent_but_username_limit_is_shared(
    client: TestClient,
    clock: FakeClock,
    login_mock: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ip = "192.0.2.11"
    monkeypatch.setattr(dependencies, "get_client_ip", lambda request: ip)

    for _ in range(5):
        assert login(client).status_code == 200
    for i in range(5):
        assert login(client, f"other_{i}").status_code == 200
    assert_limited(login(client, "new_user"), 12)

    ip = "192.0.2.22"
    assert_limited(login(client), 60)
    assert login(client, "new_user").status_code == 200
    assert login_mock.await_count == 11


def test_rate_limits_do_not_block_me_or_logout(
    client: TestClient, clock: FakeClock, login_mock: AsyncMock
) -> None:
    user_id = uuid4()

    async def create_session(session, manager, username, password, password_executor):
        return manager.create_session(user_id)

    login_mock.side_effect = create_session
    for _ in range(5):
        assert login(client).status_code == 200
    assert_limited(login(client), 60)
    assert client.get("/api/users/me").json() == {"user_id": str(user_id)}
    assert client.post("/api/users/logout").status_code == 204
    assert client.get("/api/users/me").status_code == 401


def test_csrf_rejection_does_not_consume_registration_tokens(
    client: TestClient, clock: FakeClock, register_mock: AsyncMock
) -> None:
    for _ in range(3):
        response = client.post(
            "/api/users",
            json={"username": "valid_user", "password": "password123"},
            headers={"Origin": "https://untrusted.example"},
        )
        assert response.status_code == 403
    register_mock.assert_not_called()
    for _ in range(3):
        assert register(client).status_code == 201
    assert_limited(register(client), 60)


def test_get_client_ip_rejects_missing_client() -> None:
    request = Request({"type": "http", "client": None})
    with pytest.raises(HTTPException) as exc_info:
        get_client_ip(request)
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Unable to identify client"


def test_get_client_ip_uses_peer_address_not_forwarded_header() -> None:
    request = Request(
        {
            "type": "http",
            "client": ("192.0.2.11", 12345),
            "headers": [(b"x-forwarded-for", b"192.0.2.22")],
        }
    )
    assert get_client_ip(request) == "192.0.2.11"
