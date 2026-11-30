from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    SettingsConfigDict,
)


class Settings(BaseSettings):
    """Application configuration loaded from environment variables."""

    model_config = SettingsConfigDict(frozen=True)

    database_url: str = Field(min_length=1)
    allowed_origins: Annotated[frozenset[str], NoDecode]

    @field_validator("allowed_origins", mode="before")
    @classmethod
    def parse_allowed_origins(cls, value: str) -> frozenset[str]:
        origins = frozenset(
            origin.strip() for origin in value.split(",") if origin.strip()
        )

        if not origins:
            raise ValueError("ALLOWED_ORIGINS must not be empty")

        if "*" in origins or "null" in origins:
            raise ValueError("ALLOWED_ORIGINS must contain explicit origins")

        return origins
