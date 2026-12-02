"""Tests for workspace creation, expiration, and job cleanup."""

from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from plorangelab.services import workspace_manager as workspace_module
from plorangelab.services.equity_job import EquityJob
from plorangelab.services.range_manager import RangeManager
from plorangelab.services.workspace_manager import (
    WORKSPACE_TTL,
    WorkspaceManager,
    WorkspaceManagerClosedError,
)


@pytest.fixture
def resources() -> SimpleNamespace:
    return SimpleNamespace(
        ratings={4: object(), 5: object()},
        rank_lookup=object(),
    )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    time = {"now": 100.0}
    monkeypatch.setattr(workspace_module, "monotonic", lambda: time["now"])
    return time


def test_create_workspace(resources: SimpleNamespace, clock: dict[str, float]) -> None:
    manager = WorkspaceManager(resources)

    workspace_id = manager.create_workspace()

    assert isinstance(workspace_id, str) and workspace_id
    assert len(manager.workspaces) == 1

    workspace = manager.workspaces[workspace_id]
    assert isinstance(workspace.manager, RangeManager)
    assert workspace.last_activity == clock["now"]
    assert workspace.manager.resources.ratings is resources.ratings
    assert workspace.manager.resources.rank_lookup is resources.rank_lookup


def test_workspaces_have_independent_range_managers(resources: SimpleNamespace) -> None:
    manager = WorkspaceManager(resources)

    first_id = manager.create_workspace()
    second_id = manager.create_workspace()

    assert first_id != second_id
    first = manager.workspaces[first_id].manager
    second = manager.workspaces[second_id].manager

    assert first is not second
    assert first._current_state.ranges is not second._current_state.ranges
    assert first._current_state.ranges == second._current_state.ranges == [None] * 6


def test_get_workspace_refreshes_activity(
    resources: SimpleNamespace,
    clock: dict[str, float],
) -> None:
    manager = WorkspaceManager(resources)
    workspace_id = manager.create_workspace()
    workspace = manager.workspaces[workspace_id]

    clock["now"] += WORKSPACE_TTL - 1

    assert manager.get_workspace(workspace_id) is workspace
    assert workspace.last_activity == clock["now"]
    assert not workspace.closed


def test_idle_workspace_expires(
    resources: SimpleNamespace,
    clock: dict[str, float],
) -> None:
    manager = WorkspaceManager(resources)
    workspace_id = manager.create_workspace()
    workspace = manager.workspaces[workspace_id]

    clock["now"] += WORKSPACE_TTL + 1

    assert manager.get_workspace(workspace_id) is None
    assert workspace.closed
    assert workspace_id not in manager.workspaces
    assert manager.get_workspace("unknown-id") is None


def test_running_job_prevents_expiration(
    resources: SimpleNamespace,
    clock: dict[str, float],
) -> None:
    manager = WorkspaceManager(resources)
    workspace_id = manager.create_workspace()
    workspace = manager.workspaces[workspace_id]
    workspace.equity_job = EquityJob(future=Future())

    clock["now"] += WORKSPACE_TTL + 1

    assert manager.get_workspace(workspace_id) is workspace
    assert workspace.last_activity == clock["now"]
    assert not workspace.closed


def test_touch_refreshes_activity_after_job_finishes(
    resources: SimpleNamespace,
    clock: dict[str, float],
) -> None:
    manager = WorkspaceManager(resources)
    workspace_id = manager.create_workspace()
    workspace = manager.workspaces[workspace_id]
    future: Future = Future()
    workspace.equity_job = EquityJob(future=future)

    clock["now"] += WORKSPACE_TTL + 1
    future.set_result(None)
    workspace.touch()  # The job's on_finished callback calls this method.

    assert workspace.last_activity == clock["now"]
    assert manager.get_workspace(workspace_id) is workspace


def test_delete_and_clear_workspaces(resources: SimpleNamespace) -> None:
    manager = WorkspaceManager(resources)
    first_id = manager.create_workspace()
    second_id = manager.create_workspace()
    first = manager.workspaces[first_id]
    second = manager.workspaces[second_id]

    manager.delete_workspace(first_id)

    assert first.closed
    assert manager.get_workspace(first_id) is None
    assert second_id in manager.workspaces
    assert not second.closed

    manager.clear()

    assert second.closed
    assert manager.workspaces == {}


def test_delete_running_workspace_requests_cancellation(
    resources: SimpleNamespace,
) -> None:
    manager = WorkspaceManager(resources)
    workspace_id = manager.create_workspace()
    workspace = manager.workspaces[workspace_id]
    job = EquityJob(future=Future())
    workspace.equity_job = job

    manager.delete_workspace(workspace_id)

    assert workspace.closed
    assert job.cancel_event.is_set()
    assert manager.get_workspace(workspace_id) is None


def test_clear_cancels_all_running_jobs(resources: SimpleNamespace) -> None:
    manager = WorkspaceManager(resources)
    workspace_ids = [manager.create_workspace() for _ in range(2)]
    workspaces = [manager.workspaces[workspace_id] for workspace_id in workspace_ids]
    jobs = [EquityJob(future=Future()) for _ in workspaces]
    for workspace, job in zip(workspaces, jobs, strict=True):
        workspace.equity_job = job

    manager.clear()

    assert manager.workspaces == {}
    assert all(workspace.closed for workspace in workspaces)
    assert all(job.cancel_event.is_set() for job in jobs)


def test_request_close_invalidates_existing_references_before_cleanup(
    resources: SimpleNamespace, clock: dict[str, float]
) -> None:
    manager = WorkspaceManager(resources)
    workspace_id = manager.create_workspace()
    workspace = manager.workspaces[workspace_id]
    old_activity = workspace.last_activity
    manager.request_close()

    assert manager.closed and workspace.owner_closed.is_set()
    assert not workspace.closed  # Physical cleanup has not run yet.
    assert manager.get_workspace(workspace_id) is None
    clock["now"] += 1
    workspace.touch()
    assert workspace.last_activity == old_activity
    with pytest.raises(WorkspaceManagerClosedError):
        manager.create_workspace()

    manager.close()
    assert workspace.closed and not manager.workspaces


def test_creation_rechecks_invalidation_after_construction(
    resources: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = WorkspaceManager(resources)
    started = Event()
    release = Event()

    def paused_constructor(resources):
        started.set()
        assert release.wait(timeout=5)
        return RangeManager(resources)

    monkeypatch.setattr(workspace_module, "RangeManager", paused_constructor)
    with ThreadPoolExecutor(max_workers=1) as executor:
        creation = executor.submit(manager.create_workspace)
        try:
            assert started.wait(timeout=5)
            # request_close must not acquire the registry lock held by creation.
            manager.request_close()
        finally:
            release.set()
        with pytest.raises(WorkspaceManagerClosedError):
            creation.result(timeout=5)
    manager.close()
    assert not manager.workspaces


@pytest.mark.parametrize(
    ("elapsed", "expired"),
    [(1799, False), (1800, False), (1801, True)],
)
def test_workspace_expiration_boundary(
    resources: SimpleNamespace,
    clock: dict[str, float],
    elapsed: int,
    expired: bool,
) -> None:
    manager = WorkspaceManager(resources)
    workspace_id = manager.create_workspace()
    workspace = manager.workspaces[workspace_id]

    # Use the specified 30-minute lifetime, not the implementation constant.
    clock["now"] += elapsed

    result = manager.get_workspace(workspace_id)
    if expired:
        assert result is None
        assert workspace.closed
        assert workspace_id not in manager.workspaces
    else:
        assert result is workspace
        assert not workspace.closed
        assert workspace.last_activity == clock["now"]


def test_lookup_rejects_closed_workspace_still_registered(
    resources: SimpleNamespace,
) -> None:
    manager = WorkspaceManager(resources)
    workspace_id = manager.create_workspace()
    workspace = manager.workspaces[workspace_id]

    # Simulate deletion after marking closed but before removing the entry.
    with workspace.lock:
        workspace.closed = True

    assert not workspace.owner_closed.is_set()
    assert manager.get_workspace(workspace_id) is None
    manager.delete_workspace(workspace_id)
    assert not manager.workspaces


def test_lookup_rechecks_owner_after_registry_lookup(
    resources: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = WorkspaceManager(resources)
    workspace_id = manager.create_workspace()
    workspace = manager.workspaces[workspace_id]
    original_lock = workspace.lock
    entered = Event()

    class ObservedLock:
        def __enter__(self):
            entered.set()
            original_lock.acquire()
            return self

        def __exit__(self, *exc):
            original_lock.release()

    monkeypatch.setattr(workspace, "lock", ObservedLock())
    with ThreadPoolExecutor(max_workers=1) as executor:
        with original_lock:
            lookup = executor.submit(manager.get_workspace, workspace_id)
            assert entered.wait(timeout=5)
            # Lookup passed the manager check but cannot acquire the workspace lock.
            manager.request_close()
            assert not workspace.closed
        assert lookup.result(timeout=5) is None

    manager.close()
    assert workspace.closed
    assert not manager.workspaces


def test_delete_unknown_workspace_is_no_op(resources: SimpleNamespace) -> None:
    manager = WorkspaceManager(resources)
    workspace_id = manager.create_workspace()
    workspace = manager.workspaces[workspace_id]

    manager.delete_workspace("unknown-id")

    assert manager.workspaces == {workspace_id: workspace}
    assert not workspace.closed
