import asyncio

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


class UsernameAlreadyExistsError(Exception):
    """Raised when a username is already registered."""


class InvalidCredentialsError(Exception):
    """Raised when the supplied username or password is invalid."""


async def register_user(session: AsyncSession, username: str, password: str) -> User:
    password_hash = await asyncio.to_thread(hash_password, password)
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
) -> str:
    username = username.lower()
    async with session.begin():
        user = await get_user_by_username(session, username)

    password_hash = user.password_hash if user is not None else DUMMY_PASSWORD_HASH

    is_valid = await asyncio.to_thread(verify_password, password, password_hash)

    if user is None or not is_valid:
        raise InvalidCredentialsError

    return auth_manager.create_session(user.id)
