"""FastAPI test application and lifespan fixture."""

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from plorangelab.api import main as api_module

from ._helpers import authenticate


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    # API tests require configuration but never connect to the database.
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+psycopg://test_user:test_password@192.0.2.1:1/plorangelab_test?connect_timeout=1",
    )

    monkeypatch.setenv("ALLOWED_ORIGINS", "https://testserver")

    resources = SimpleNamespace(
        ratings={4: object(), 5: object()},
        rank_lookup=object(),
    )
    load_resources = Mock(return_value=resources)
    monkeypatch.setattr(api_module, "load_resources", load_resources)

    # Runs the real FastAPI lifespan and its bounded ThreadPoolExecutor.
    with TestClient(
        api_module.app,
        base_url="https://testserver",
        headers={"Origin": "https://testserver"},
    ) as test_client:
        load_resources.assert_called_once_with()
        yield test_client


@pytest.fixture
def authenticated_client(client: TestClient) -> TestClient:
    authenticate(client)
    return client
