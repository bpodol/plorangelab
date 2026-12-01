"""Test the in-memory authentication session manager."""

import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import uuid4

import pytest

from plorangelab.services import auth_session_manager as auth_module
from plorangelab.services.auth_session_manager import AuthSessionManager


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Mock:
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "datetime", clock)
    return clock


def test_create_session_stores_only_token_digest_and_session_metadata(
    clock: Mock,
) -> None:
    manager = AuthSessionManager()
    user_id = uuid4()
    token = manager.create_session(user_id)
    digest = sha256(token.encode()).digest()

    assert isinstance(token, str)
    assert len(token) == 43
    assert set(manager._sessions) == {digest}

    session = manager._sessions[digest]
    assert session.user_id == user_id
    assert session.created_at == clock.now.return_value
    assert session.expires_at == session.created_at + timedelta(hours=24)
    assert manager.get_user_id(token) == user_id
    assert manager.get_user_id(digest.hex()) is None


def test_create_session_generates_independent_tokens() -> None:
    manager = AuthSessionManager()
    first_user = uuid4()
    second_user = uuid4()

    first = manager.create_session(first_user)
    second = manager.create_session(first_user)
    third = manager.create_session(second_user)

    assert len({first, second, third}) == 3
    assert manager.get_user_id(first) == first_user
    assert manager.get_user_id(second) == first_user
    assert manager.get_user_id(third) == second_user


def test_create_session_uses_secure_token_generator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generator = Mock(wraps=auth_module.secrets.token_urlsafe)
    monkeypatch.setattr(
        auth_module, "secrets", SimpleNamespace(token_urlsafe=generator)
    )

    AuthSessionManager().create_session(uuid4())

    generator.assert_called_once_with(32)


def test_unknown_token_returns_none() -> None:
    manager = AuthSessionManager()
    token = manager.create_session(uuid4())

    assert manager.get_user_id("unknown-token") is None
    assert len(manager._sessions) == 1
    assert manager.get_user_id(token) is not None


def test_revoke_session_is_idempotent_and_preserves_other_sessions() -> None:
    manager = AuthSessionManager()
    user_id = uuid4()
    first = manager.create_session(user_id)
    second = manager.create_session(user_id)

    manager.revoke_session(first)
    manager.revoke_session(first)
    manager.revoke_session("unknown-token")

    assert manager.get_user_id(first) is None
    assert manager.get_user_id(second) == user_id
    assert set(manager._sessions) == {sha256(second.encode()).digest()}


@pytest.mark.parametrize("offset_seconds", [-1, 0, 1])
def test_get_user_id_enforces_expiration_and_removes_expired_session(
    clock: Mock,
    offset_seconds: int,
) -> None:
    manager = AuthSessionManager()
    user_id = uuid4()
    token = manager.create_session(user_id)
    digest = sha256(token.encode()).digest()

    clock.now.return_value += timedelta(hours=24, seconds=offset_seconds)

    if offset_seconds < 0:
        assert manager.get_user_id(token) == user_id
        assert digest in manager._sessions
    else:
        assert manager.get_user_id(token) is None
        assert digest not in manager._sessions
        assert manager.get_user_id(token) is None


def test_remove_expired_sessions_preserves_valid_sessions(clock: Mock) -> None:
    manager = AuthSessionManager()
    user_id = uuid4()
    expired = manager.create_session(user_id)
    expired_second = manager.create_session(user_id)

    clock.now.return_value += timedelta(hours=1)
    valid = manager.create_session(user_id)

    clock.now.return_value += timedelta(hours=23)
    manager.remove_expired_sessions()

    # Inspect storage before lookup: lookup would otherwise remove expired entries.
    assert set(manager._sessions) == {sha256(valid.encode()).digest()}
    assert manager.get_user_id(expired) is None
    assert manager.get_user_id(expired_second) is None
    assert manager.get_user_id(valid) == user_id


def test_remove_expired_sessions_is_safe_when_nothing_expires(clock: Mock) -> None:
    manager = AuthSessionManager()
    manager.remove_expired_sessions()
    assert not manager._sessions

    user_id = uuid4()
    token = manager.create_session(user_id)
    manager.remove_expired_sessions()

    assert manager.get_user_id(token) == user_id


@pytest.mark.asyncio
async def test_cleanup_loop_runs_repeatedly_and_propagates_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = AuthSessionManager()
    events: list[str] = []
    sleep_calls = 0

    async def fake_sleep(seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        events.append("sleep")
        assert seconds == auth_module.CLEANUP_INTERVAL
        if sleep_calls == 3:
            raise asyncio.CancelledError

    cleanup = Mock(side_effect=lambda: events.append("cleanup"))
    monkeypatch.setattr(auth_module, "asyncio", SimpleNamespace(sleep=fake_sleep))
    monkeypatch.setattr(manager, "remove_expired_sessions", cleanup)

    with pytest.raises(asyncio.CancelledError):
        await manager.cleanup_loop()

    assert events == ["sleep", "cleanup", "sleep", "cleanup", "sleep"]
    assert cleanup.call_args_list == [call(), call()]
