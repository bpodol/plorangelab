"""REST endpoints for filters and nested groups in an authenticated workspace.

Support creating, activating, deactivating, deleting, and retrieving filters
and groups for a player's active street. RangeManager handles evaluation and
state management. Requests require a valid authentication cookie and a
workspace belonging to that login; otherwise return HTTP 401 or 404.
"""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from ..dependencies import (
    PlayerId,
    WorkspaceDep,
    editable_workspace,
)
from ..schemas import (
    FilterCreateRequest,
    GroupCreateRequest,
    PlayerFilterSnapshotResponse,
    SetActiveRequest,
)

# Nested group paths are passed as repeated query parameters:
# ?path=outer&path=inner identifies the parent group hierarchy.
FilterPath = Annotated[tuple[str, ...], Query()]

router = APIRouter(
    prefix="/api/workspaces/{workspace_id}/players/{player_id}",
    tags=["filters"],
)


@router.post("/filters", status_code=201, response_model=PlayerFilterSnapshotResponse)
def create_filter(
    player_id: PlayerId, request: FilterCreateRequest, workspace: WorkspaceDep
):
    """Create a filter in the player's active street.

    Evaluates the supplied expression against the street's base
    range and saves the resulting selection.

    The optional name defaults to the filter expression. The path
    identifies the parent group, or the root when omitted.

    Returns:
        HTTP 201 with the updated player snapshot.

    Raises:
        HTTPException: 404 if the workspace is missing or expired.
        HTTPException: 409 if an equity calculation is unfinished.
        HTTPException: 422 if the expression, name, or path is invalid,
            or the target location already contains the name.
    """

    with editable_workspace(workspace):
        try:
            snapshot = workspace.manager.add_filter(
                expression=request.expression,
                slot_index=player_id,
                name=request.name,
                path=request.path,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        return PlayerFilterSnapshotResponse.model_validate(snapshot)


@router.post("/groups", status_code=201, response_model=PlayerFilterSnapshotResponse)
def create_group(
    player_id: PlayerId, request: GroupCreateRequest, workspace: WorkspaceDep
):
    """Create an empty filter group at the specified path.

    Groups may contain individual filters and other groups.
    New groups start inactive, even when their parent is active.

    Returns:
        HTTP 201 with the updated player snapshot.

    Raises:
        HTTPException: 404 if the workspace is missing or expired.
        HTTPException: 409 if an equity calculation is unfinished.
        HTTPException: 422 if the group name or path is invalid,
            or the name already exists at the target location.
    """

    with editable_workspace(workspace):
        try:
            snapshot = workspace.manager.add_group(
                name=request.name,
                slot_index=player_id,
                path=request.path,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        return PlayerFilterSnapshotResponse.model_validate(snapshot)


@router.patch("/groups/{name}", response_model=PlayerFilterSnapshotResponse)
@router.patch("/filters/{name}", response_model=PlayerFilterSnapshotResponse)
def set_filter_active(
    player_id: PlayerId,
    name: str,
    request: SetActiveRequest,
    workspace: WorkspaceDep,
    path: FilterPath = (),
):
    """Activate or deactivate a saved filter or group.

    The optional query path identifies the target's parent groups.
    Activating a filter also activates its ancestors; activating a
    group activates all descendants.

    Deactivating a group recursively deactivates its descendants.

    Returns:
        HTTP 200 with the updated player snapshot.

    Raises:
        HTTPException: 404 if the workspace is missing or expired.
        HTTPException: 409 if an equity calculation is unfinished.
        HTTPException: 422 if the target does not exist or cannot
            be activated because it matches no hands.
    """

    with editable_workspace(workspace):
        try:
            snapshot = workspace.manager.set_filter_active(
                name=name,
                slot_index=player_id,
                active=request.active,
                path=path,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        return PlayerFilterSnapshotResponse.model_validate(snapshot)


@router.post("/filters/clear", response_model=PlayerFilterSnapshotResponse)
def clear_filters(player_id: PlayerId, workspace: WorkspaceDep):
    """Deactivate all filters and groups in the active street.

    Preserves saved filter expressions, groups, and their hierarchy.
    The player's effective range returns to the street's base range.

    Returns:
        HTTP 200 with the updated player snapshot.

    Raises:
        HTTPException: 404 if the workspace is missing or expired.
        HTTPException: 409 if an equity calculation is unfinished.
        HTTPException: 422 if the player slot is empty.
    """

    with editable_workspace(workspace):
        try:
            snapshot = workspace.manager.clear_filters(player_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        return PlayerFilterSnapshotResponse.model_validate(snapshot)


# Both URLs delegate to the same tree operation; the manager
# resolves the node by its name and parent path.
@router.delete("/filters/{name}", response_model=PlayerFilterSnapshotResponse)
@router.delete("/groups/{name}", response_model=PlayerFilterSnapshotResponse)
def delete_filter_or_group(
    player_id: PlayerId,
    name: str,
    workspace: WorkspaceDep,
    path: FilterPath = (),
):
    """Delete a filter or group from the player's active street.

    Deleting a group also removes all its descendants. The optional
    query path identifies the target's parent group hierarchy.

    The resulting active range is recalculated after deletion.

    Returns:
        HTTP 200 with the updated player snapshot.

    Raises:
        HTTPException: 404 if the workspace is missing or expired.
        HTTPException: 409 if an equity calculation is unfinished.
        HTTPException: 422 if the target or its parent path does
            not exist.
    """

    with editable_workspace(workspace):
        try:
            snapshot = workspace.manager.delete_filter(name, player_id, path)
        except ValueError as exc:
            raise HTTPException(422, detail=str(exc)) from exc

        return PlayerFilterSnapshotResponse.model_validate(snapshot)
