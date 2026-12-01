"""Manage process-local authentication sessions and token expiration."""

import asyncio
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID

SESSION_TTL = timedelta(hours=24)
CLEANUP_INTERVAL = 3600


@dataclass(frozen=True)
class AuthSession:
    """Store immutable user identity and UTC session timestamps."""

    user_id: UUID
    created_at: datetime
    expires_at: datetime


class AuthSessionManager:
    """Own the in-memory registry of authentication sessions.

    Only SHA-256 digests of randomly generated bearer tokens are stored.
    Sessions have a fixed 24-hour lifetime; lookups do not extend it.
    Multiple sessions may belong to the same user.

    The registry is intended for access from a single asyncio event loop.
    It is not thread-safe, shared across processes, or persisted across
    application restarts.
    """

    def __init__(self) -> None:
        self._sessions: dict[bytes, AuthSession] = {}

    def create_session(self, user_id: UUID) -> str:
        """Create a session for a user and return its raw bearer token.

        The caller must deliver the token to the client securely. Only its
        digest and session metadata remain in the registry.
        """

        token = secrets.token_urlsafe(32)

        token_hash = sha256(token.encode()).digest()
        created_at = datetime.now(UTC)

        self._sessions[token_hash] = AuthSession(
            user_id=user_id,
            created_at=created_at,
            expires_at=created_at + SESSION_TTL,
        )

        return token

    def revoke_session(self, token: str) -> None:
        """Remove the matching session, doing nothing if it does not exist."""

        token_hash = sha256(token.encode()).digest()
        self._sessions.pop(token_hash, None)

    def remove_expired_sessions(self) -> None:
        """Remove all sessions whose expiration time has been reached."""

        now = datetime.now(UTC)

        expired_tokens = [
            token
            for token, session in self._sessions.items()
            if session.expires_at <= now
        ]

        for token in expired_tokens:
            del self._sessions[token]

    def get_user_id(self, token: str) -> UUID | None:
        """Return the user ID for a valid token or None otherwise.

        Expired sessions are removed on access. Successful lookups do not
        refresh the expiration time.
        """

        token_hash = sha256(token.encode()).digest()
        session = self._sessions.get(token_hash)

        if session is None:
            return None

        if session.expires_at <= datetime.now(UTC):
            del self._sessions[token_hash]
            return None

        return session.user_id

    async def cleanup_loop(self) -> None:
        """Periodically remove expired sessions until the task is cancelled.

        The application lifespan owns and cancels this background task.
        """

        while True:
            await asyncio.sleep(CLEANUP_INTERVAL)
            self.remove_expired_sessions()
