"""Shared HTTP/WebSocket test builders; no fixtures or test cases."""

from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from plorangelab.equity import EquityResult
from plorangelab.services.auth_session_manager import AuthSession
from plorangelab.services.workspace_manager import WorkspaceManager


def authenticate(client: TestClient, user_id: UUID | None = None) -> str:
    """Create a real login on the application's event loop, without a database."""
    assert client.portal is not None
    token = client.portal.call(
        client.app.state.auth_manager.create_session, user_id or uuid4()
    )
    client.cookies.set("session_token", token)
    return token


def get_auth_session(client: TestClient) -> AuthSession:
    assert client.portal is not None
    session = client.portal.call(
        client.app.state.auth_manager.get_session, client.cookies["session_token"]
    )
    assert session is not None
    return session


def get_workspace_manager(client: TestClient) -> WorkspaceManager:
    return get_auth_session(client).workspace_manager


def create_workspace(client: TestClient) -> str:
    response = client.post("/api/workspaces")
    assert response.status_code == 201
    return response.json()["workspace_id"]


def add_player(
    client: TestClient,
    workspace_id: str,
    slot: int,
    hands: str,
) -> None:
    response = client.put(
        f"/api/workspaces/{workspace_id}/players/{slot}",
        json={"hands": hands},
    )
    assert response.status_code == 200, response.text


def add_two_players(client: TestClient, workspace_id: str) -> None:
    add_player(client, workspace_id, 0, "AsAhQcJd")
    add_player(client, workspace_id, 4, "KsKhTd9c")


def equity_result(equities: dict[int, float] | None = None) -> EquityResult:
    """Small completed result with equities keyed by player slot."""
    return EquityResult(
        equities=equities if equities is not None else {0: 0.6, 4: 0.4},
        method="exact",
        margins_of_error=None,
        simulations=None,
        attempts=None,
        stop_reason=None,
        sampler=None,
        effective_samples=None,
    )


def equity_progress() -> EquityResult:
    """Representative Monte Carlo progress keyed by player slot."""
    return EquityResult(
        equities={0: 0.6, 4: 0.4},
        method="monte-carlo",
        margins_of_error={0: 0.01, 4: 0.01},
        simulations=1000,
        attempts=1000,
        stop_reason=None,
        sampler="rejection",
        effective_samples=None,
    )


def ws_url(workspace_id: str) -> str:
    return f"/api/workspaces/{workspace_id}/equity/ws"


def start_message(mode: int = 4, target_moe: float = 0.002) -> dict:
    return {"type": "start", "target_moe": target_moe}
