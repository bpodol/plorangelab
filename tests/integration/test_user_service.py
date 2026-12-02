import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from psycopg.errors import NotNullViolation, UniqueViolation
from sqlalchemy import event, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from plorangelab.db import User, create_user
from plorangelab.security.passwords import DUMMY_PASSWORD_HASH, verify_password
from plorangelab.services import users as user_service
from plorangelab.services.auth_session_manager import AuthSessionManager
from plorangelab.services.password_executor import (
    PasswordExecutor,
    PasswordExecutorFullError,
)
from plorangelab.services.users import (
    InvalidCredentialsError,
    UsernameAlreadyExistsError,
    login,
    register_user,
)


@pytest.mark.asyncio
async def test_register_user_persists_user_with_hashed_password(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
) -> None:
    username = "registered_user"
    password = "example_password"

    user = await register_user(db_session, username, password, password_executor)

    assert user.id is not None
    assert user.username == username
    assert user.created_at is not None
    assert user.password_hash != password
    assert verify_password(password, user.password_hash) is True
    assert not db_session.in_transaction()

    user_id = user.id
    db_session.expunge_all()

    persisted_user = await db_session.get(User, user_id)

    assert persisted_user is not None
    assert persisted_user.username == username
    assert verify_password(password, persisted_user.password_hash) is True


@pytest.mark.asyncio
async def test_register_user_rejects_duplicate_username(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
) -> None:
    username = "duplicate_user"

    original_user = await register_user(
        db_session,
        username,
        "original_password",
        password_executor,
    )
    original_id = original_user.id
    original_hash = original_user.password_hash

    with pytest.raises(UsernameAlreadyExistsError) as exc_info:
        await register_user(
            db_session,
            username,
            "different_password",
            password_executor,
        )

    assert isinstance(exc_info.value.__cause__, IntegrityError)
    assert not db_session.in_transaction()

    result = await db_session.scalars(select(User).where(User.username == username))
    users = result.all()

    assert len(users) == 1
    assert users[0].id == original_id
    assert users[0].password_hash == original_hash
    assert verify_password("original_password", users[0].password_hash) is True


@pytest.mark.asyncio
async def test_register_user_session_remains_usable_after_duplicate(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
) -> None:
    await register_user(db_session, "first_user", "password", password_executor)

    with pytest.raises(UsernameAlreadyExistsError):
        await register_user(db_session, "first_user", "password", password_executor)

    second_user = await register_user(
        db_session,
        "second_user",
        "password",
        password_executor,
    )

    assert second_user.id is not None
    assert second_user.username == "second_user"
    assert not db_session.in_transaction()


@pytest.mark.asyncio
async def test_register_user_propagates_unrelated_integrity_error(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def invalid_create_user(
        session: AsyncSession,
        username: str,
        password_hash: str,
    ) -> User:
        await session.execute(
            insert(User).values(
                username=username,
                password_hash=None,
            )
        )
        raise AssertionError("Expected a NOT NULL violation")

    monkeypatch.setattr(user_service, "create_user", invalid_create_user)

    with pytest.raises(IntegrityError) as exc_info:
        await register_user(db_session, "new_user", "password", password_executor)

    assert isinstance(exc_info.value.orig, NotNullViolation)
    assert not db_session.in_transaction()


@pytest.mark.asyncio
async def test_register_user_propagates_unrelated_unique_violation(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing_user = await register_user(
        db_session,
        "existing_user",
        "password",
        password_executor,
    )
    existing_id = existing_user.id

    async def conflicting_create_user(
        session: AsyncSession,
        username: str,
        password_hash: str,
    ) -> User:
        await session.execute(
            insert(User).values(
                id=existing_id,
                username=username,
                password_hash=password_hash,
            )
        )
        raise AssertionError("Expected a primary key violation")

    monkeypatch.setattr(user_service, "create_user", conflicting_create_user)

    with pytest.raises(IntegrityError) as exc_info:
        await register_user(db_session, "new_user", "password", password_executor)

    original_error = exc_info.value.orig

    assert isinstance(original_error, UniqueViolation)
    assert original_error.diag.constraint_name != "uq_users_username"
    assert not db_session.in_transaction()


@pytest.mark.asyncio
async def test_register_user_rolls_back_after_successful_flush(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = RuntimeError("Unexpected registration failure")

    async def failing_create_user(
        session: AsyncSession,
        username: str,
        password_hash: str,
    ) -> User:
        await create_user(session, username, password_hash)
        raise error

    monkeypatch.setattr(user_service, "create_user", failing_create_user)

    with pytest.raises(RuntimeError) as exc_info:
        await register_user(db_session, "failed_user", "password", password_executor)

    assert exc_info.value is error
    assert not db_session.in_transaction()

    user = await db_session.scalar(select(User).where(User.username == "failed_user"))

    assert user is None


@pytest.mark.asyncio
async def test_register_user_propagates_hashing_failure(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = RuntimeError("Password hashing failed")

    def failing_hash_password(password: str) -> str:
        raise error

    create_user_mock = AsyncMock()

    monkeypatch.setattr(user_service, "hash_password", failing_hash_password)
    monkeypatch.setattr(user_service, "create_user", create_user_mock)

    with pytest.raises(RuntimeError) as exc_info:
        await register_user(db_session, "failed_user", "password", password_executor)

    assert exc_info.value is error
    create_user_mock.assert_not_called()
    assert not db_session.in_transaction()


@pytest.mark.asyncio
async def test_register_user_hashes_password_before_transaction(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event_loop_thread_id = threading.get_ident()
    hashing_thread_ids: list[int] = []
    hashing_completed = threading.Event()
    transaction_start_states: list[bool] = []

    original_hash_password = user_service.hash_password

    def recording_hash_password(password: str) -> str:
        hashing_thread_ids.append(threading.get_ident())

        password_hash = original_hash_password(password)

        hashing_completed.set()
        return password_hash

    def record_transaction_start(
        session: Session,
        transaction: SessionTransaction,
    ) -> None:
        if transaction.parent is None:
            transaction_start_states.append(hashing_completed.is_set())

    monkeypatch.setattr(user_service, "hash_password", recording_hash_password)
    submit_mock = AsyncMock(wraps=password_executor.submit)
    monkeypatch.setattr(password_executor, "submit", submit_mock)

    event.listen(
        db_session.sync_session,
        "after_transaction_create",
        record_transaction_start,
    )

    try:
        await register_user(db_session, "new_user", "password", password_executor)
    finally:
        event.remove(
            db_session.sync_session,
            "after_transaction_create",
            record_transaction_start,
        )

    submit_mock.assert_awaited_once_with(recording_hash_password, "password")
    assert len(hashing_thread_ids) == 1
    assert hashing_thread_ids[0] != event_loop_thread_id
    assert hashing_completed.is_set()
    assert transaction_start_states == [True]


@pytest.mark.asyncio
async def test_register_user_rolls_back_on_commit_failure(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
) -> None:
    error = RuntimeError("Commit failed")

    def fail_commit(session: Session) -> None:
        raise error

    event.listen(
        db_session.sync_session,
        "before_commit",
        fail_commit,
    )

    try:
        with pytest.raises(RuntimeError) as exc_info:
            await register_user(
                db_session,
                "failed_user",
                "password",
                password_executor,
            )
    finally:
        event.remove(
            db_session.sync_session,
            "before_commit",
            fail_commit,
        )

    assert exc_info.value is error
    assert not db_session.in_transaction()

    user = await db_session.scalar(select(User).where(User.username == "failed_user"))

    assert user is None


@pytest.mark.asyncio
async def test_register_user_normalizes_username(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
) -> None:
    user = await register_user(
        db_session,
        "MixedCase_User123",
        "example_password",
        password_executor,
    )

    assert user.username == "mixedcase_user123"
    assert not db_session.in_transaction()

    user_id = user.id
    db_session.expunge_all()

    persisted_user = await db_session.get(User, user_id)

    assert persisted_user is not None
    assert persisted_user.username == "mixedcase_user123"


@pytest.mark.asyncio
async def test_register_user_rejects_case_insensitive_duplicate(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
) -> None:
    original_user = await register_user(
        db_session,
        "MixedCase_User",
        "original_password",
        password_executor,
    )

    original_id = original_user.id
    original_hash = original_user.password_hash

    with pytest.raises(UsernameAlreadyExistsError):
        await register_user(
            db_session,
            "MIXEDCASE_USER",
            "different_password",
            password_executor,
        )

    assert not db_session.in_transaction()

    result = await db_session.scalars(
        select(User).where(
            User.username.in_(
                [
                    "MixedCase_User",
                    "MIXEDCASE_USER",
                    "mixedcase_user",
                ]
            )
        )
    )
    users = result.all()

    assert len(users) == 1
    assert users[0].id == original_id
    assert users[0].username == "mixedcase_user"
    assert users[0].password_hash == original_hash


@pytest.mark.asyncio
async def test_login_returns_valid_token_for_normalized_username(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
) -> None:
    auth_manager = AuthSessionManager(SimpleNamespace())
    password = " Example_password "
    user = await register_user(
        db_session,
        "MixedCase_User",
        password,
        password_executor,
    )
    user_id = user.id
    db_session.expunge_all()

    token = await login(
        db_session,
        auth_manager,
        "MIXEDCASE_USER",
        password,
        password_executor,
    )

    assert isinstance(token, str)
    assert token
    assert await auth_manager.get_user_id(token) == user_id
    assert not db_session.in_transaction()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("username", "password", "existing_user"),
    [
        ("existing_user", "wrong_password", True),
        ("existing_user", " Example_PASSWORD ", True),
        ("existing_user", "Example_password", True),
        ("missing_user", "wrong_password", False),
        ("missing_user", "dummypassword", False),
    ],
    ids=[
        "incorrect-password",
        "password-case-sensitive",
        "password-whitespace-sensitive",
        "missing-user",
        "missing-user-matching-dummy-password",
    ],
)
async def test_login_rejects_invalid_credentials_without_creating_session(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
    monkeypatch: pytest.MonkeyPatch,
    username: str,
    password: str,
    existing_user: bool,
) -> None:
    user = await register_user(
        db_session,
        "existing_user",
        " Example_password ",
        password_executor,
    )
    expected_hash = user.password_hash if existing_user else DUMMY_PASSWORD_HASH
    auth_manager = AuthSessionManager(SimpleNamespace())
    verify_mock = Mock(wraps=verify_password)
    create_session_mock = Mock(wraps=auth_manager.create_session)
    monkeypatch.setattr(user_service, "verify_password", verify_mock)
    monkeypatch.setattr(auth_manager, "create_session", create_session_mock)

    with pytest.raises(InvalidCredentialsError):
        await login(db_session, auth_manager, username, password, password_executor)

    verify_mock.assert_called_once_with(password, expected_hash)
    create_session_mock.assert_not_called()
    assert not db_session.in_transaction()


@pytest.mark.asyncio
async def test_login_creates_independent_sessions(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
) -> None:
    auth_manager = AuthSessionManager(SimpleNamespace())
    first_user = await register_user(
        db_session,
        "first_user",
        "first_password",
        password_executor,
    )
    second_user = await register_user(
        db_session,
        "second_user",
        "second_password",
        password_executor,
    )

    first_token = await login(
        db_session,
        auth_manager,
        "first_user",
        "first_password",
        password_executor,
    )
    second_token = await login(
        db_session,
        auth_manager,
        "first_user",
        "first_password",
        password_executor,
    )
    third_token = await login(
        db_session,
        auth_manager,
        "second_user",
        "second_password",
        password_executor,
    )

    assert len({first_token, second_token, third_token}) == 3
    assert await auth_manager.get_user_id(first_token) == first_user.id
    assert await auth_manager.get_user_id(second_token) == first_user.id
    assert await auth_manager.get_user_id(third_token) == second_user.id

    await auth_manager.revoke_session(first_token)

    assert await auth_manager.get_user_id(first_token) is None
    assert await auth_manager.get_user_id(second_token) == first_user.id
    assert await auth_manager.get_user_id(third_token) == second_user.id
    assert not db_session.in_transaction()


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_user", [True, False])
async def test_login_verifies_password_off_thread_after_transaction_ends(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
    monkeypatch: pytest.MonkeyPatch,
    existing_user: bool,
) -> None:
    auth_manager = AuthSessionManager(SimpleNamespace())
    password = "example_password"
    user = await register_user(db_session, "existing_user", password, password_executor)
    username = user.username if existing_user else "missing_user"
    expected_hash = user.password_hash if existing_user else DUMMY_PASSWORD_HASH
    user_id = user.id
    event_loop_thread_id = threading.get_ident()
    transaction_ended = threading.Event()
    verification_calls: list[tuple[int, bool, str, str]] = []

    def record_transaction_end(
        session: Session,
        transaction: SessionTransaction,
    ) -> None:
        if transaction.parent is None:
            transaction_ended.set()

    def recording_verify_password(password: str, password_hash: str) -> bool:
        verification_calls.append(
            (
                threading.get_ident(),
                transaction_ended.is_set(),
                password,
                password_hash,
            )
        )
        return verify_password(password, password_hash)

    monkeypatch.setattr(user_service, "verify_password", recording_verify_password)
    submit_mock = AsyncMock(wraps=password_executor.submit)
    monkeypatch.setattr(password_executor, "submit", submit_mock)
    event.listen(
        db_session.sync_session,
        "after_transaction_end",
        record_transaction_end,
    )

    try:
        if existing_user:
            token = await login(
                db_session,
                auth_manager,
                username,
                password,
                password_executor,
            )
            assert await auth_manager.get_user_id(token) == user_id
        else:
            with pytest.raises(InvalidCredentialsError):
                await login(
                    db_session,
                    auth_manager,
                    username,
                    password,
                    password_executor,
                )
    finally:
        event.remove(
            db_session.sync_session,
            "after_transaction_end",
            record_transaction_end,
        )

    submit_mock.assert_awaited_once_with(
        recording_verify_password, password, expected_hash
    )
    assert len(verification_calls) == 1
    (thread_id, ended_before_verification, actual_password, actual_hash) = (
        verification_calls[0]
    )
    assert thread_id != event_loop_thread_id
    assert ended_before_verification is True
    assert actual_password == password
    assert actual_hash == expected_hash
    assert not db_session.in_transaction()


@pytest.mark.asyncio
async def test_login_propagates_database_lookup_failure(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth_manager = AuthSessionManager(SimpleNamespace())
    error = RuntimeError("User lookup failed")
    original_lookup = user_service.get_user_by_username
    verify_mock = Mock(wraps=verify_password)
    create_session_mock = Mock(wraps=auth_manager.create_session)

    async def failing_lookup(session: AsyncSession, username: str) -> User | None:
        await original_lookup(session, username)
        raise error

    monkeypatch.setattr(user_service, "get_user_by_username", failing_lookup)
    monkeypatch.setattr(user_service, "verify_password", verify_mock)
    monkeypatch.setattr(auth_manager, "create_session", create_session_mock)

    with pytest.raises(RuntimeError) as exc_info:
        await login(
            db_session,
            auth_manager,
            "missing_user",
            "example_password",
            password_executor,
        )

    assert exc_info.value is error
    verify_mock.assert_not_called()
    create_session_mock.assert_not_called()
    assert not db_session.in_transaction()


@pytest.mark.asyncio
async def test_login_propagates_transaction_completion_failure(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await register_user(
        db_session,
        "existing_user",
        "example_password",
        password_executor,
    )
    auth_manager = AuthSessionManager(SimpleNamespace())
    error = RuntimeError("Commit failed")
    verify_mock = Mock(wraps=verify_password)
    create_session_mock = Mock(wraps=auth_manager.create_session)
    monkeypatch.setattr(user_service, "verify_password", verify_mock)
    monkeypatch.setattr(auth_manager, "create_session", create_session_mock)

    def fail_commit(session: Session) -> None:
        raise error

    event.listen(db_session.sync_session, "before_commit", fail_commit)

    try:
        with pytest.raises(RuntimeError) as exc_info:
            await login(
                db_session,
                auth_manager,
                "existing_user",
                "example_password",
                password_executor,
            )
    finally:
        event.remove(db_session.sync_session, "before_commit", fail_commit)

    assert exc_info.value is error
    verify_mock.assert_not_called()
    create_session_mock.assert_not_called()
    assert not db_session.in_transaction()


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_user", [True, False])
async def test_login_propagates_password_verification_failure(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
    monkeypatch: pytest.MonkeyPatch,
    existing_user: bool,
) -> None:
    user = await register_user(
        db_session,
        "existing_user",
        "example_password",
        password_executor,
    )
    username = user.username if existing_user else "missing_user"
    expected_hash = user.password_hash if existing_user else DUMMY_PASSWORD_HASH
    auth_manager = AuthSessionManager(SimpleNamespace())
    error = RuntimeError("Password verification failed")
    verify_mock = Mock(side_effect=error)
    create_session_mock = Mock(wraps=auth_manager.create_session)
    monkeypatch.setattr(user_service, "verify_password", verify_mock)
    monkeypatch.setattr(auth_manager, "create_session", create_session_mock)

    with pytest.raises(RuntimeError) as exc_info:
        await login(
            db_session,
            auth_manager,
            username,
            "example_password",
            password_executor,
        )

    assert exc_info.value is error
    verify_mock.assert_called_once_with("example_password", expected_hash)
    create_session_mock.assert_not_called()
    assert not db_session.in_transaction()


@pytest.mark.asyncio
async def test_register_user_propagates_executor_overload_without_creating_user(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = PasswordExecutorFullError()
    submit_mock = AsyncMock(side_effect=error)
    create_user_mock = AsyncMock()
    monkeypatch.setattr(password_executor, "submit", submit_mock)
    monkeypatch.setattr(user_service, "create_user", create_user_mock)

    with pytest.raises(PasswordExecutorFullError) as exc_info:
        await register_user(db_session, "new_user", "password", password_executor)

    assert exc_info.value is error
    submit_mock.assert_awaited_once_with(user_service.hash_password, "password")
    create_user_mock.assert_not_called()
    assert not db_session.in_transaction()


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_user", [True, False])
async def test_login_propagates_executor_overload_without_creating_session(
    db_session: AsyncSession,
    password_executor: PasswordExecutor,
    monkeypatch: pytest.MonkeyPatch,
    existing_user: bool,
) -> None:
    user = await register_user(
        db_session, "existing_user", "example_password", password_executor
    )
    username = user.username if existing_user else "missing_user"
    expected_hash = user.password_hash if existing_user else DUMMY_PASSWORD_HASH
    auth_manager = AuthSessionManager(SimpleNamespace())
    error = PasswordExecutorFullError()
    submit_mock = AsyncMock(side_effect=error)
    create_session_mock = Mock(wraps=auth_manager.create_session)
    monkeypatch.setattr(password_executor, "submit", submit_mock)
    monkeypatch.setattr(auth_manager, "create_session", create_session_mock)

    with pytest.raises(PasswordExecutorFullError) as exc_info:
        await login(
            db_session, auth_manager, username, "example_password", password_executor
        )

    assert exc_info.value is error
    submit_mock.assert_awaited_once_with(
        user_service.verify_password, "example_password", expected_hash
    )
    create_session_mock.assert_not_called()
    assert not db_session.in_transaction()
