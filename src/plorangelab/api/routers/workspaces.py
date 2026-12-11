"""REST endpoints for workspace creation and community board management.

The authenticated login's WorkspaceManager owns workspace lifecycle.
The workspace's RangeManager handles board and mode changes. Existing
/api/sessions URLs and the session_id response field are retained for clients.
"""

from fastapi import APIRouter, HTTPException

from plorangelab.services.workspace_manager import WorkspaceManagerClosedError

from ..dependencies import WorkspaceDep, WorkspaceManagerDep, editable_workspace
from ..schemas import (
    BoardRequest,
    BoardResponse,
    ModeRequest,
    PlayerFilterSnapshotResponse,
    WorkspaceResponse,
)

router = APIRouter(
    prefix="/api/workspaces",
    tags=["workspaces"],
)


@router.post("", status_code=201, response_model=WorkspaceResponse)
def create_workspace(workspace_manager: WorkspaceManagerDep):
    """Create a workspace with six initially empty player slots.

    Returns HTTP 201 with its identifier in the existing session_id response
    field. Missing, invalid, or revoked authentication returns HTTP 401.
    """

    try:
        workspace_id = workspace_manager.create_workspace()
    except WorkspaceManagerClosedError as exc:
        raise HTTPException(401, "Invalid or expired authentication session") from exc
    return WorkspaceResponse(workspace_id=workspace_id)


@router.put("/{workspace_id}/mode", status_code=204)
def change_mode(request: ModeRequest, workspace: WorkspaceDep):
    """Change the game mode of an authenticated workspace.

    Workspace mutations are rejected during unfinished equity calculations.
    """

    with editable_workspace(workspace):
        try:
            workspace.manager.change_mode(request.mode)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.put("/{workspace_id}/board", response_model=BoardResponse)
def change_board(request: BoardRequest, workspace: WorkspaceDep):
    """Update or clear the shared community board.

    Accepts a board containing 3, 4, or 5 cards in concatenated
    two-character notation. A null board clears the community
    cards and returns all players to preflop.

    Updates the ranges of occupied player slots and returns their
    current hand counts, weighted filter coverage, and filter trees.

    Returns:
        HTTP 200 with six player snapshots in player slot order.
        Empty slots are represented by None.

    Raises:
        HTTPException: 404 if the workspace is missing or expired.
        HTTPException: 409 if an equity calculation is unfinished.
        HTTPException: 422 if the board change is invalid.
    """

    with editable_workspace(workspace):
        try:
            snapshots = workspace.manager.change_board(request.board)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        return BoardResponse(
            players=[
                PlayerFilterSnapshotResponse.model_validate(snapshot)
                if snapshot is not None
                else None
                for snapshot in snapshots
            ]
        )
