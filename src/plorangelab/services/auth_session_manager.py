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
    user_id: UUID
    created_at: datetime
    expires_at: datetime


class AuthSessionManager:
    def __init__(self) -> None:
        self._sessions: dict[bytes, AuthSession] = {}

    def create_session(self, user_id: UUID) -> str:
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
        token_hash = sha256(token.encode()).digest()
        self._sessions.pop(token_hash, None)

    def remove_expired_sessions(self) -> None:
        now = datetime.now(UTC)

        expired_tokens = [
            token
            for token, session in self._sessions.items()
            if session.expires_at <= now
        ]

        for token in expired_tokens:
            del self._sessions[token]

    def get_user_id(self, token: str) -> UUID | None:
        token_hash = sha256(token.encode()).digest()
        session = self._sessions.get(token_hash)

        if session is None:
            return None

        if session.expires_at <= datetime.now(UTC):
            del self._sessions[token_hash]
            return None

        return session.user_id

    async def cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(CLEANUP_INTERVAL)
            self.remove_expired_sessions()
