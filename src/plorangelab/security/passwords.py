"""Hash and verify passwords using Argon2.

Password operations are synchronous and computationally expensive. Async
callers should offload them rather than block the event loop.
"""

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

hasher = PasswordHasher()


def hash_password(password: str) -> str:
    """Return an encoded Argon2 password hash with a generated salt."""

    return hasher.hash(password)


def verify_password(
    password: str,
    password_hash: str,
) -> bool:
    """Return True for a matching password and False for a mismatch.

    Invalid hashes and other verification errors propagate to the caller.
    """

    try:
        return hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False


DUMMY_PASSWORD_HASH = hash_password("dummypassword")
