"""HTTP API contracts for workspace, player range, and board operations."""

from time import monotonic

import pytest
from fastapi.testclient import TestClient

from plorangelab.services import workspace_manager as workspace_manager_module

from ._helpers import add_player, create_workspace, get_workspace_manager

pytestmark = pytest.mark.usefixtures("authenticated_client")


def test_create_workspace(client: TestClient) -> None:
    first = create_workspace(client)
    second = create_workspace(client)

    assert first != second
    workspaces = get_workspace_manager(client).workspaces
    assert first in workspaces
    assert second in workspaces
    assert workspaces[first].manager is not workspaces[second].manager


def test_unknown_and_expired_workspaces(client: TestClient) -> None:
    unknown = client.put("/api/workspaces/not-a-workspace/board", json={"board": None})
    assert unknown.status_code == 404

    workspace_id = create_workspace(client)
    workspaces = get_workspace_manager(client).workspaces
    workspaces[workspace_id].last_activity = (
        monotonic() - workspace_manager_module.WORKSPACE_TTL - 1
    )

    expired = client.put(f"/api/workspaces/{workspace_id}/board", json={"board": None})
    assert expired.status_code == 404
    assert workspace_id not in workspaces


def test_add_and_delete_range(client: TestClient) -> None:
    workspace_id = create_workspace(client)
    url = f"/api/workspaces/{workspace_id}/players/3"

    added = client.put(
        url,
        json={"hands": "AsAhQcJd,KsKhTd9c"},
    )
    assert added.status_code == 200
    assert added.json() == {
        "base_hands": 2,
        "filtered_hands": 2,
        "filtered_coverage": 1.0,
        "filters": {},  # No board: no generated filters.
    }

    manager = get_workspace_manager(client).workspaces[workspace_id].manager
    assert manager._current_state.ranges[3] is not None

    deleted = client.delete(url)
    assert deleted.status_code == 204
    assert manager._current_state.ranges[3] is None


def test_board_updates_and_clearing_persist(client: TestClient) -> None:
    workspace_id = create_workspace(client)
    add_player(client, workspace_id, 0, "AsAhQcJd,7s8s9cTc")
    manager = get_workspace_manager(client).workspaces[workspace_id].manager
    url = f"/api/workspaces/{workspace_id}/board"

    changed = client.put(url, json={"board": "AsKd2c"})
    assert changed.status_code == 200
    changed_players = changed.json()["players"]
    assert len(changed_players) == 6
    assert changed_players[1:] == [None] * 5
    flop_snapshot = changed_players[0]
    assert flop_snapshot["base_hands"] == 1
    assert flop_snapshot["filtered_hands"] == 1
    assert flop_snapshot["filtered_coverage"] == pytest.approx(1.0)
    # The HTTP contract exposes the tree constructed by the backend.
    # Its exact generated expressions are tested by the generator's own suite.
    flop_player = manager._current_state.ranges[0]
    assert flop_player is not None
    assert flop_snapshot["filters"] == flop_player.get_tree()
    assert flop_snapshot["filters"]
    assert manager._current_state.board is not None
    assert len(flop_player.current_range.hands) == 1

    cleared = client.put(url, json={"board": None})
    assert cleared.status_code == 200
    assert cleared.json() == {
        "players": [
            {
                "base_hands": 2,
                "filtered_hands": 2,
                "filtered_coverage": 1.0,
                "filters": {},
            },
            None,
            None,
            None,
            None,
            None,
        ]
    }
    assert manager._current_state.board is None
    assert manager._active_street == 0
    assert len(manager._current_state.ranges[0].current_range.hands) == 2


@pytest.mark.parametrize(
    ("method", "player_id", "payload"),
    [
        ("put", 6, {"hands": "AsAhQcJd", "mode": 4}),
        ("put", 0, {"hands": "AsAsQcJd", "mode": 4}),
        ("put", "board", {"board": "As"}),
    ],
)
def test_invalid_http_input_returns_422(
    client: TestClient,
    method: str,
    player_id: str,
    payload: dict,
) -> None:
    workspace_id = create_workspace(client)
    response = getattr(client, method)(
        f"/api/workspaces/{workspace_id}/players/{player_id}", json=payload
    )
    assert response.status_code == 422


def test_change_mode_succeeds_without_players(client: TestClient) -> None:
    workspace_id = create_workspace(client)
    manager = get_workspace_manager(client).workspaces[workspace_id].manager

    assert manager.mode == 4

    response = client.put(
        f"/api/workspaces/{workspace_id}/mode",
        json={"mode": 5},
    )

    assert response.status_code == 204
    assert response.content == b""
    assert manager.mode == 5
    assert manager._current_state.ranges == [None] * 6

    # New ranges must use the updated mode.
    add_player(client, workspace_id, 0, "AsAhKdQcJs")
    assert manager._current_state.ranges[0].base_range.hands.shape[1] == 5


def test_change_mode_rejects_existing_players(client: TestClient) -> None:
    workspace_id = create_workspace(client)
    add_player(client, workspace_id, 0, "AsAhQcJd")

    manager = get_workspace_manager(client).workspaces[workspace_id].manager
    original_streets = manager._streets
    original_player = manager._current_state.ranges[0]

    response = client.put(
        f"/api/workspaces/{workspace_id}/mode",
        json={"mode": 5},
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "Cannot change mode with active player ranges"}
    assert manager.mode == 4
    assert manager._streets is original_streets
    assert manager._current_state.ranges[0] is original_player


def test_change_mode_to_same_mode_is_no_op(client: TestClient) -> None:
    workspace_id = create_workspace(client)
    add_player(client, workspace_id, 0, "AsAhQcJd")

    manager = get_workspace_manager(client).workspaces[workspace_id].manager
    original_streets = manager._streets

    response = client.put(
        f"/api/workspaces/{workspace_id}/mode",
        json={"mode": 4},
    )

    assert response.status_code == 204
    assert manager.mode == 4
    assert manager._streets is original_streets


@pytest.mark.parametrize(
    "payload",
    [
        {"mode": 0},
        {"mode": 6},
        {"mode": "invalid"},
        {},
    ],
)
def test_invalid_mode_returns_422(
    client: TestClient,
    payload: dict,
) -> None:
    workspace_id = create_workspace(client)
    manager = get_workspace_manager(client).workspaces[workspace_id].manager

    response = client.put(
        f"/api/workspaces/{workspace_id}/mode",
        json=payload,
    )

    assert response.status_code == 422
    assert manager.mode == 4


def test_change_mode_preserves_board_without_players(
    client: TestClient,
) -> None:
    workspace_id = create_workspace(client)
    manager = get_workspace_manager(client).workspaces[workspace_id].manager

    board_response = client.put(
        f"/api/workspaces/{workspace_id}/board",
        json={"board": "AsKd2c"},
    )
    assert board_response.status_code == 200

    original_state = manager._current_state
    original_board = original_state.board

    response = client.put(
        f"/api/workspaces/{workspace_id}/mode",
        json={"mode": 5},
    )

    assert response.status_code == 204
    assert manager.mode == 5
    assert manager._current_state is original_state
    assert manager._current_state.board is original_board


def test_add_range_on_board_returns_generated_filter_snapshot(
    client: TestClient,
) -> None:
    workspace_id = create_workspace(client)
    board_url = f"/api/workspaces/{workspace_id}/board"
    range_url = f"/api/workspaces/{workspace_id}/players/0"

    response = client.put(board_url, json={"board": "2c3d5h"})
    assert response.status_code == 200

    added = client.put(range_url, json={"hands": "AsAhQcJd,KsKhTd9c"})
    assert added.status_code == 200
    snapshot = added.json()
    assert snapshot["base_hands"] == 2
    assert snapshot["filtered_hands"] == 2
    assert snapshot["filtered_coverage"] == pytest.approx(1.0)

    manager = get_workspace_manager(client).workspaces[workspace_id].manager
    player = manager._current_state.ranges[0]
    assert player is not None
    assert snapshot["filters"] == player.get_tree()
    assert snapshot["filters"]


def test_create_workspace_rejects_invalidated_manager(client: TestClient) -> None:
    owner = get_workspace_manager(client)
    owner.request_close()

    # Model the interval after auth resolution but before workspace creation.
    response = client.post("/api/workspaces")

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or expired authentication session"}
    assert not owner.workspaces
