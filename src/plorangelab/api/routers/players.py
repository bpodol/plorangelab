"""REST endpoints for creating, replacing, and removing player ranges.

Each workspace supports six player slots, indexed from 0 to 5. The workspace's
RangeManager handles range encoding and player state. Requests require a valid
authentication cookie and a workspace belonging to that login; otherwise
return HTTP 401 or 404.
"""

from fastapi import APIRouter, HTTPException

from ..dependencies import (
    PlayerId,
    WorkspaceDep,
    editable_workspace,
)
from ..schemas import PlayerFilterSnapshotResponse, RangeRequest

router = APIRouter(
    prefix="/api/workspaces/{workspace_id}/players",
    tags=["players"],
)


@router.put("/{player_id}", response_model=PlayerFilterSnapshotResponse)
def add_range(player_id: PlayerId, request: RangeRequest, workspace: WorkspaceDep):
    """Create or replace the range assigned to a player slot.

    Accepts a range expression and PLO mode. Replacing an occupied
    slot discards its previous range and filter configurations.

    If a community board is already selected, hands conflicting
    with that board are removed from the new range.

    Returns:
        HTTP 200 with the added player snapshot.

    Raises:
        HTTPException: 404 if the workspace is missing or expired.
        HTTPException: 409 if an equity calculation is unfinished.
        HTTPException: 422 if the player index or range is invalid.
    """

    with editable_workspace(workspace):
        try:
            snapshot = workspace.manager.add_range(
                request.hands,
                player_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        return PlayerFilterSnapshotResponse.model_validate(snapshot)


@router.delete("/{player_id}", status_code=204)
def delete_range(player_id: PlayerId, workspace: WorkspaceDep):
    """Remove the range assigned to a player slot.

    Clears the player's range and all associated street and filter
    states without affecting other player slots or the shared board.

    Removing an already empty slot is allowed.

    Returns:
        HTTP 204 with no response body.

    Raises:
        HTTPException: 404 if the workspace is missing or expired.
        HTTPException: 409 if an equity calculation is unfinished.
        HTTPException: 422 if the player index is outside 0-5.
    """

    with editable_workspace(workspace):
        try:
            workspace.manager.remove_range(player_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
