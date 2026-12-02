"""Test the in-memory authentication session manager."""

import asyncio
from concurrent.futures import Future
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest

from plorangelab.services import auth_session_manager as auth_module
from plorangelab.services.auth_session_manager import AuthSessionManager
from plorangelab.services.equity_job import EquityJob


@pytest.fixture
def resources() -> SimpleNamespace:
    return SimpleNamespace(ratings={4: object(), 5: object()}, rank_lookup=object())


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Mock:
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "datetime", clock)
    return clock


@pytest.mark.asyncio
async def test_create_session_stores_only_token_digest_and_session_metadata(
    resources: SimpleNamespace,
    clock: Mock,
) -> None:
    manager = AuthSessionManager(resources)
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
    assert await manager.get_user_id(token) == user_id
    assert await manager.get_user_id(digest.hex()) is None


@pytest.mark.asyncio
async def test_create_session_generates_independent_tokens(
    resources: SimpleNamespace,
) -> None:
    manager = AuthSessionManager(resources)
    first_user = uuid4()
    second_user = uuid4()

    first = manager.create_session(first_user)
    second = manager.create_session(first_user)
    third = manager.create_session(second_user)

    assert len({first, second, third}) == 3
    assert await manager.get_user_id(first) == first_user
    assert await manager.get_user_id(second) == first_user
    assert await manager.get_user_id(third) == second_user


@pytest.mark.asyncio
async def test_create_session_uses_secure_token_generator(
    resources: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generator = Mock(wraps=auth_module.secrets.token_urlsafe)
    monkeypatch.setattr(
        auth_module, "secrets", SimpleNamespace(token_urlsafe=generator)
    )

    AuthSessionManager(resources).create_session(uuid4())

    generator.assert_called_once_with(32)


@pytest.mark.asyncio
async def test_unknown_token_returns_none(resources: SimpleNamespace) -> None:
    manager = AuthSessionManager(resources)
    token = manager.create_session(uuid4())

    assert await manager.get_user_id("unknown-token") is None
    assert len(manager._sessions) == 1
    assert await manager.get_user_id(token) is not None


@pytest.mark.asyncio
async def test_revoke_session_is_idempotent_and_preserves_other_sessions(
    resources: SimpleNamespace,
) -> None:
    manager = AuthSessionManager(resources)
    user_id = uuid4()
    first = manager.create_session(user_id)
    second = manager.create_session(user_id)

    await manager.revoke_session(first)
    await manager.revoke_session(first)
    await manager.revoke_session("unknown-token")

    assert await manager.get_user_id(first) is None
    assert await manager.get_user_id(second) == user_id
    assert set(manager._sessions) == {sha256(second.encode()).digest()}


@pytest.mark.parametrize("offset_seconds", [-1, 0, 1])
@pytest.mark.asyncio
async def test_get_user_id_enforces_expiration_and_removes_expired_session(
    resources: SimpleNamespace,
    clock: Mock,
    offset_seconds: int,
) -> None:
    manager = AuthSessionManager(resources)
    user_id = uuid4()
    token = manager.create_session(user_id)
    digest = sha256(token.encode()).digest()

    clock.now.return_value += timedelta(hours=24, seconds=offset_seconds)

    if offset_seconds < 0:
        assert await manager.get_user_id(token) == user_id
        assert digest in manager._sessions
    else:
        assert await manager.get_user_id(token) is None
        assert digest not in manager._sessions
        assert await manager.get_user_id(token) is None


@pytest.mark.asyncio
async def test_remove_expired_sessions_preserves_valid_sessions(
    resources: SimpleNamespace,
    clock: Mock,
) -> None:
    manager = AuthSessionManager(resources)
    user_id = uuid4()
    expired = manager.create_session(user_id)
    expired_second = manager.create_session(user_id)

    clock.now.return_value += timedelta(hours=1)
    valid = manager.create_session(user_id)

    clock.now.return_value += timedelta(hours=23)
    await manager.remove_expired_sessions()

    # Inspect storage before lookup: lookup would otherwise remove expired entries.
    assert set(manager._sessions) == {sha256(valid.encode()).digest()}
    assert await manager.get_user_id(expired) is None
    assert await manager.get_user_id(expired_second) is None
    assert await manager.get_user_id(valid) == user_id


@pytest.mark.asyncio
async def test_remove_expired_sessions_is_safe_when_nothing_expires(
    resources: SimpleNamespace,
    clock: Mock,
) -> None:
    manager = AuthSessionManager(resources)
    await manager.remove_expired_sessions()
    assert not manager._sessions

    user_id = uuid4()
    token = manager.create_session(user_id)
    await manager.remove_expired_sessions()

    assert await manager.get_user_id(token) == user_id


@pytest.mark.asyncio
async def test_cleanup_loop_runs_repeatedly_and_propagates_cancellation(
    resources: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = AuthSessionManager(resources)
    events: list[str] = []
    sleep_calls = 0

    async def fake_sleep(seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        events.append("sleep")
        assert seconds == auth_module.CLEANUP_INTERVAL
        if sleep_calls == 3:
            raise asyncio.CancelledError

    cleanup = AsyncMock(side_effect=lambda: events.append("cleanup"))
    monkeypatch.setattr(auth_module, "asyncio", SimpleNamespace(sleep=fake_sleep))
    monkeypatch.setattr(manager, "remove_expired_sessions", cleanup)

    with pytest.raises(asyncio.CancelledError):
        await manager.cleanup_loop()

    assert events == ["sleep", "cleanup", "sleep", "cleanup", "sleep"]
    assert cleanup.await_args_list == [call(), call()]


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", ["lookup", "periodic"])
async def test_expiration_closes_owned_workspaces(
    resources: SimpleNamespace, clock: Mock, cleanup: str
) -> None:
    manager = AuthSessionManager(resources)
    token = manager.create_session(uuid4())
    session = await manager.get_session(token)
    assert session is not None
    owner = session.workspace_manager
    workspace = owner.workspaces[owner.create_workspace()]
    job = EquityJob(future=Future())
    workspace.equity_job = job

    clock.now.return_value += auth_module.SESSION_TTL
    if cleanup == "lookup":
        assert await manager.get_session(token) is None
    else:
        await manager.remove_expired_sessions()

    assert session.revoked.is_set()
    assert owner.closed and not owner.workspaces
    assert workspace.closed and job.cancel_event.is_set()
    assert await manager.get_session(token) is None


@pytest.mark.asyncio
async def test_cancelled_revocation_does_not_abandon_cleanup(
    resources: SimpleNamespace,
) -> None:
    manager = AuthSessionManager(resources)
    token = manager.create_session(uuid4())
    session = await manager.get_session(token)
    assert session is not None
    owner = session.workspace_manager
    workspace = owner.workspaces[owner.create_workspace()]
    job = EquityJob(future=Future())
    workspace.equity_job = job

    # Keep the worker's cleanup blocked while revocation runs on the event loop.
    workspace.lock.acquire()
    revoke = asyncio.create_task(manager.revoke_session(token))
    try:
        await asyncio.wait_for(session.revoked.wait(), timeout=2)
        assert owner.closed and workspace.owner_closed.is_set()
        assert await manager.get_session(token) is None
        revoke.cancel()
        with pytest.raises(asyncio.CancelledError):
            await revoke
        assert manager._cleanup_tasks
        assert not workspace.closed
    finally:
        workspace.lock.release()
        await asyncio.gather(revoke, return_exceptions=True)
        await asyncio.wait_for(manager.close(), timeout=2)

    assert workspace.closed and job.cancel_event.is_set()
    assert not owner.workspaces
    assert not manager._cleanup_tasks
    with pytest.raises(RuntimeError):
        manager.create_session(uuid4())


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["close", "remove_expired_sessions"])
async def test_batch_cleanup_waits_for_all_tasks_after_one_fails(
    resources: SimpleNamespace,
    clock: Mock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    operation: str,
) -> None:
    manager = AuthSessionManager(resources)
    first = await manager.get_session(manager.create_session(uuid4()))
    second = await manager.get_session(manager.create_session(uuid4()))
    assert first is not None and second is not None
    failed = asyncio.Event()
    started = asyncio.Event()
    release = asyncio.Event()
    completed = asyncio.Event()
    original_close = second.workspace_manager.close
    bad_close = Mock(side_effect=RuntimeError("cleanup failed"))
    monkeypatch.setattr(first.workspace_manager, "close", bad_close)

    async def controlled_to_thread(function):
        if function is bad_close:
            try:
                function()
            finally:
                failed.set()
        else:
            started.set()
            await release.wait()
            original_close()
            completed.set()

    monkeypatch.setattr(auth_module.asyncio, "to_thread", controlled_to_thread)
    clock.now.return_value += auth_module.SESSION_TTL
    cleanup = asyncio.create_task(getattr(manager, operation)())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.wait_for(failed.wait(), timeout=2)
        # Let done callbacks and gather's exception processing execute.
        for _ in range(3):
            await asyncio.sleep(0)
        assert not cleanup.done()
    finally:
        release.set()
        await asyncio.wait_for(cleanup, timeout=2)
        await asyncio.wait_for(completed.wait(), timeout=2)

    assert completed.is_set()
    assert not manager._sessions
    assert not manager._cleanup_tasks
    assert "Workspace cleanup failed" in caplog.text
