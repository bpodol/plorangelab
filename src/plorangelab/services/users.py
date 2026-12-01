"""Orchestrate user registration and authentication.

Coordinates database transactions, password operations, and authentication
session creation without depending on HTTP request or response objects.
"""

from psycopg.errors import UniqueViolation
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from plorangelab.db import User, create_user, get_user_by_username
from plorangelab.security.passwords import (
    DUMMY_PASSWORD_HASH,
    hash_password,
    verify_password,
)

from .auth_session_manager import AuthSessionManager
from .password_executor import PasswordExecutor


class UsernameAlreadyExistsError(Exception):
    """Raised when a username is already registered."""


class InvalidCredentialsError(Exception):
    """Raised when the supplied username or password is invalid."""


async def register_user(
    session: AsyncSession,
    username: str,
    password: str,
    password_executor: PasswordExecutor,
) -> User:
    """Register a user with a lowercase username and a hashed password.

    Hashes the password through the shared bounded executor before opening
    the database transaction. The supplied session must not have an active
    transaction.

    Returns:
        The persisted user after a successful commit.

    Raises:
        UsernameAlreadyExistsError: If the username uniqueness constraint
            is violated.
        IntegrityError: If another database integrity constraint is violated.
        PasswordExecutorFullError: If password processing capacity is exhausted.
            No database transaction is opened.
    """

    password_hash = await password_executor.submit(hash_password, password)
    username = username.lower()

    try:
        async with session.begin():
            user = await create_user(session, username, password_hash)

    except IntegrityError as exc:
        if (
            isinstance(exc.orig, UniqueViolation)
            and exc.orig.diag.constraint_name == "uq_users_username"
        ):
            raise UsernameAlreadyExistsError(username) from exc

        raise

    return user


async def login(
    session: AsyncSession,
    auth_manager: AuthSessionManager,
    username: str,
    password: str,
    password_executor: PasswordExecutor,
) -> str:
    """Verify credentials and create an authentication session.

    Looks up the lowercase username in a database transaction and verifies
    the password through the shared bounded executor after the transaction
    ends. A dummy hash is used for unknown usernames to reduce timing
    differences.

    The supplied session must not have an active transaction and must retain
    loaded user attributes after commit (expire_on_commit=False).

    Returns:
        The raw session token for the authenticated user.

    Raises:
        InvalidCredentialsError: If the user does not exist or the password
            does not match. No authentication session is created.
        PasswordExecutorFullError: If password processing capacity is exhausted.
            No authentication session is created.
    """

    username = username.lower()
    async with session.begin():
        user = await get_user_by_username(session, username)

    password_hash = user.password_hash if user is not None else DUMMY_PASSWORD_HASH

    is_valid = await password_executor.submit(verify_password, password, password_hash)

    if user is None or not is_valid:
        raise InvalidCredentialsError

    return auth_manager.create_session(user.id)
