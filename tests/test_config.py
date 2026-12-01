"""Validate the allowed-origin environment configuration."""

import pytest
from pydantic import ValidationError

from plorangelab.config import Settings


@pytest.fixture(autouse=True)
def database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/test")


@pytest.mark.parametrize(
    ("raw_origins", "expected"),
    [
        ("https://example.com", frozenset({"https://example.com"})),
        (
            "http://localhost:5173,https://example.com",
            frozenset({"http://localhost:5173", "https://example.com"}),
        ),
        (
            " , https://example.com , , http://localhost:5173,https://example.com, ",
            frozenset({"https://example.com", "http://localhost:5173"}),
        ),
    ],
)
def test_settings_parses_allowed_origins(
    monkeypatch: pytest.MonkeyPatch,
    raw_origins: str,
    expected: frozenset[str],
) -> None:
    monkeypatch.setenv("ALLOWED_ORIGINS", raw_origins)

    settings = Settings()

    assert isinstance(settings.allowed_origins, frozenset)
    assert settings.allowed_origins == expected


def test_settings_requires_allowed_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLOWED_ORIGINS", raising=False)

    with pytest.raises(ValidationError) as exc_info:
        Settings()

    errors = exc_info.value.errors()
    assert [(error["loc"], error["type"]) for error in errors] == [
        (("allowed_origins",), "missing"),
    ]


@pytest.mark.parametrize("raw_origins", ["", "   ", " , , "])
def test_settings_rejects_empty_allowed_origins(
    monkeypatch: pytest.MonkeyPatch,
    raw_origins: str,
) -> None:
    monkeypatch.setenv("ALLOWED_ORIGINS", raw_origins)

    with pytest.raises(ValidationError, match="ALLOWED_ORIGINS must not be empty"):
        Settings()


@pytest.mark.parametrize(
    "raw_origins",
    ["*", "null", "https://example.com, *", "https://example.com, null"],
)
def test_settings_rejects_non_explicit_origins(
    monkeypatch: pytest.MonkeyPatch,
    raw_origins: str,
) -> None:
    monkeypatch.setenv("ALLOWED_ORIGINS", raw_origins)

    with pytest.raises(
        ValidationError, match="ALLOWED_ORIGINS must contain explicit origins"
    ):
        Settings()


def test_settings_allowed_origins_cannot_be_reassigned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://example.com")
    settings = Settings()

    with pytest.raises(ValidationError) as exc_info:
        settings.allowed_origins = frozenset({"https://other.example"})

    assert exc_info.value.errors()[0]["type"] == "frozen_instance"
