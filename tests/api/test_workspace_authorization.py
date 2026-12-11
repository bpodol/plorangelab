"""Exercise authentication and ownership through the real HTTP dependencies."""

from concurrent.futures import Future
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from plorangelab.api.dependencies import editable_workspace, locked_workspace
from plorangelab.services import auth_session_manager as auth_module
from plorangelab.services.equity_job import EquityJob

from ._helpers import authenticate, create_workspace, equity_result, get_auth_session

# Preserve the public session URLs until the separate API migration.
WORKSPACE_ENDPOINTS = [
    ("PUT", "/mode", {"mode": 4}),
    ("PUT", "/board", {"board": None}),
    ("PUT", "/players/0", {"hands": "AsAhQcJd"}),
    ("DELETE", "/players/0", None),
    ("POST", "/players/0/filters", {"expression": "AA"}),
    ("POST", "/players/0/groups", {"name": "group"}),
    ("PATCH", "/players/0/filters/filter", {"active": True}),
    ("PATCH", "/players/0/groups/group", {"active": True}),
    ("POST", "/players/0/filters/clear", None),
    ("DELETE", "/players/0/filters/filter", None),
    ("DELETE", "/players/0/groups/group", None),
    ("POST", "/equity", {"target_moe": 0.002}),
    ("POST", "/equity/{job_id}/cancel", None),
    ("GET", "/equity/{job_id}/events", None),
]


@pytest.mark.parametrize("credential", [None, "unknown", "expired"])
def test_workspace_routes_require_valid_authentication(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, credential: str | None
) -> None:
    if credential == "expired":
        monkeypatch.setattr(auth_module, "SESSION_TTL", timedelta(seconds=-1))
        authenticate(client)
    elif credential is not None:
        client.cookies.set("session_token", credential)

    assert client.post("/api/workspaces").status_code == 401
    for method, suffix, payload in WORKSPACE_ENDPOINTS:
        url = "/api/workspaces/unknown" + suffix.format(job_id="unknown")
        response = client.request(method, url, json=payload)
        assert response.status_code == 401, (method, url, response.text)


@pytest.mark.parametrize("same_user", [True, False])
def test_foreign_workspace_is_not_accessible_from_another_login(
    client: TestClient, same_user: bool
) -> None:
    owner_id = uuid4()
    owner_token = authenticate(client, owner_id)
    workspace_id = create_workspace(client)
    owner = get_auth_session(client)
    workspace = owner.workspace_manager.get_workspace(workspace_id)
    assert workspace is not None
    # If access leaks, the SSE request must terminate rather than hang.
    job = EquityJob(future=Future())
    job.future.set_result(equity_result())
    workspace.equity_job = job

    authenticate(client, owner_id if same_user else uuid4())
    other_workspace_id = create_workspace(client)
    for method, suffix, payload in WORKSPACE_ENDPOINTS:
        url = f"/api/sessions/{workspace_id}" + suffix.format(job_id=job.job_id)
        response = client.request(method, url, json=payload)
        assert response.status_code == 404, (method, url, response.text)

    assert (
        client.put(
            f"/api/workspaces/{other_workspace_id}/board", json={"board": None}
        ).status_code
        == 200
    )
    client.cookies.set("session_token", owner_token)
    assert (
        client.put(
            f"/api/workspaces/{workspace_id}/board", json={"board": None}
        ).status_code
        == 200
    )


def test_logout_closes_all_owned_workspaces_and_preserves_other_login(
    client: TestClient,
) -> None:
    user_id = uuid4()
    first_token = authenticate(client, user_id)
    first = get_auth_session(client)
    ids = [create_workspace(client) for _ in range(2)]
    workspaces = [first.workspace_manager.workspaces[key] for key in ids]
    jobs = [EquityJob(future=Future()) for _ in workspaces]
    for workspace, job in zip(workspaces, jobs, strict=True):
        workspace.equity_job = job

    other_token = authenticate(client, user_id)
    other_id = create_workspace(client)
    other = get_auth_session(client)
    client.cookies.set("session_token", first_token)
    assert client.post("/api/users/logout").status_code == 204
    assert first.revoked.is_set()
    assert first.workspace_manager.closed
    assert not first.workspace_manager.workspaces
    assert all(workspace.closed for workspace in workspaces)
    assert all(job.cancel_event.is_set() for job in jobs)

    client.cookies.set("session_token", first_token)
    assert client.post("/api/workspaces").status_code == 401
    client.cookies.set("session_token", other_token)
    assert not other.revoked.is_set()
    assert (
        client.put(
            f"/api/workspaces/{other_id}/board", json={"board": None}
        ).status_code
        == 200
    )


def test_previously_resolved_workspace_is_rejected_after_revocation(
    client: TestClient,
) -> None:
    authenticate(client)
    workspace_id = create_workspace(client)
    owner = get_auth_session(client).workspace_manager
    workspace = owner.get_workspace(workspace_id)
    assert workspace is not None
    owner.request_close()
    assert not workspace.closed
    for guard in (locked_workspace, editable_workspace):
        with pytest.raises(HTTPException) as exc_info, guard(workspace):
            pytest.fail("Invalidated workspace was admitted")
        assert exc_info.value.status_code == 404


def test_workspace_mutations_rejected_during_unfinished_job(
    client: TestClient,
) -> None:
    authenticate(client)
    workspace_id = create_workspace(client)
    owner = get_auth_session(client).workspace_manager
    workspace = owner.get_workspace(workspace_id)
    assert workspace is not None
    job = EquityJob(future=Future())
    workspace.equity_job = job

    for method, suffix, payload in WORKSPACE_ENDPOINTS:
        if suffix.startswith("/equity"):
            continue
        response = client.request(
            method, f"/api/workspaces/{workspace_id}{suffix}", json=payload
        )
        assert response.status_code == 409, (method, suffix, response.text)
        assert workspace.equity_job is job
        assert not job.cancel_event.is_set()
