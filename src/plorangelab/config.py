"""Define immutable application settings loaded at startup."""

from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    SettingsConfigDict,
)


class Settings(BaseSettings):
    """Application configuration loaded from environment variables.

    DATABASE_URL must be nonempty. ALLOWED_ORIGINS is a comma-separated
    allowlist used for exact Origin header matching by CSRF middleware.
    """

    model_config = SettingsConfigDict(frozen=True)

    database_url: str = Field(min_length=1)
    allowed_origins: Annotated[frozenset[str], NoDecode]

    @field_validator("allowed_origins", mode="before")
    @classmethod
    def parse_allowed_origins(cls, value: str) -> frozenset[str]:
        """Normalize a comma-separated origin allowlist.

        Strip whitespace, discard empty entries, and remove duplicates.
        Reject an empty allowlist, wildcard entries, and the literal
        "null" origin. Individual origin URL syntax is not validated.

        Raises:
            ValueError: If the allowlist is empty or contains "*" or "null".
        """
        origins = frozenset(
            origin.strip() for origin in value.split(",") if origin.strip()
        )

        if not origins:
            raise ValueError("ALLOWED_ORIGINS must not be empty")

        if "*" in origins or "null" in origins:
            raise ValueError("ALLOWED_ORIGINS must contain explicit origins")

        return origins
