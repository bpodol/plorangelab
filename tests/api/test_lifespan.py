"""Configuration, database dependency, and API resource lifecycle tests."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import ValidationError

from plorangelab.api import dependencies
from plorangelab.api import main as api_module
from plorangelab.config import Settings


@pytest.fixture(autouse=True)
def allowed_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://testserver,http://localhost:5173")


def test_settings_requires_non_empty_database_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        Settings()

    monkeypatch.setenv("DATABASE_URL", "")
    with pytest.raises(ValidationError):
        Settings()


def test_settings_reads_and_freezes_database_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/test")

    settings = Settings()

    assert settings.database_url == "postgresql+psycopg://localhost/test"
    with pytest.raises(ValidationError):
        settings.database_url = "postgresql+psycopg://localhost/other"


@pytest.mark.asyncio
async def test_db_session_completes_and_is_independent_per_execution() -> None:
    sessions: list[object] = []
    closed: list[object] = []

    class SessionFactory:
        @asynccontextmanager
        async def __call__(self):
            session = object()
            sessions.append(session)
            try:
                yield session
            finally:
                closed.append(session)

    app = FastAPI()
    app.state.db_session_factory = SessionFactory()
    request = SimpleNamespace(app=app)
    yielded: list[object] = []

    for _ in range(2):
        dependency = dependencies.get_db_session(request)
        yielded.append(await anext(dependency))
        with pytest.raises(StopAsyncIteration):
            await anext(dependency)

    assert sessions[0] is yielded[0]
    assert sessions[1] is yielded[1]
    assert sessions[0] is not sessions[1]
    assert closed == sessions


@pytest.mark.asyncio
async def test_db_session_closes_and_propagates_request_error() -> None:
    session = object()
    events: list[str] = []

    @asynccontextmanager
    async def session_context():
        try:
            yield session
        finally:
            events.append("close")

    app = FastAPI()
    app.state.db_session_factory = Mock(return_value=session_context())
    dependency = dependencies.get_db_session(SimpleNamespace(app=app))
    await anext(dependency)

    with pytest.raises(RuntimeError, match="request failed"):
        await dependency.athrow(RuntimeError("request failed"))

    assert events == ["close"]


@pytest_asyncio.fixture
async def auth_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[SimpleNamespace]:
    """Track real cleanup tasks without running the hourly timer."""
    started = asyncio.Event()
    stopped = asyncio.Event()
    tasks: list[asyncio.Task[None]] = []
    events: list[str] = []

    async def cleanup_loop() -> None:
        started.set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            stopped.set()
            events.append("cancel_auth_cleanup")

    def create_task(coro) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    manager = SimpleNamespace(cleanup_loop=Mock(side_effect=cleanup_loop))
    constructor = Mock(return_value=manager)
    monkeypatch.setattr(api_module, "AuthSessionManager", constructor)
    # Replace only main's reference to asyncio, not the global module.
    monkeypatch.setattr(
        api_module,
        "asyncio",
        SimpleNamespace(
            create_task=create_task,
            to_thread=asyncio.to_thread,
            CancelledError=asyncio.CancelledError,
        ),
    )

    try:
        yield SimpleNamespace(
            manager=manager,
            constructor=constructor,
            tasks=tasks,
            started=started,
            stopped=stopped,
            events=events,
        )
    finally:
        # Prevent a regression in lifespan from leaking a task into other tests.
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_lifespan_wires_resources_and_releases_them_in_order(
    monkeypatch: pytest.MonkeyPatch,
    auth_lifecycle: SimpleNamespace,
) -> None:
    resources = object()
    engine = SimpleNamespace(dispose=AsyncMock())
    factory = object()
    manager = SimpleNamespace(clear=Mock())
    executor = SimpleNamespace(shutdown=Mock())
    password_executor = SimpleNamespace(shutdown=AsyncMock())
    order = auth_lifecycle.events
    engine.dispose.side_effect = lambda: order.append("dispose")
    manager.clear.side_effect = lambda: order.append("clear")
    password_executor.shutdown.side_effect = lambda: order.append("password_shutdown")

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/test")
    monkeypatch.setattr(api_module, "load_resources", Mock(return_value=resources))
    monkeypatch.setattr(api_module, "create_db_engine", Mock(return_value=engine))
    monkeypatch.setattr(
        api_module, "create_session_factory", Mock(return_value=factory)
    )
    monkeypatch.setattr(api_module, "SessionManager", Mock(return_value=manager))
    monkeypatch.setattr(api_module, "ThreadPoolExecutor", Mock(return_value=executor))
    monkeypatch.setattr(
        api_module, "PasswordExecutor", Mock(return_value=password_executor)
    )

    async def fake_to_thread(function, *args, **kwargs):
        order.append("shutdown")
        return function(*args, **kwargs)

    monkeypatch.setattr(api_module.asyncio, "to_thread", fake_to_thread)
    app = FastAPI()

    async with api_module.lifespan(app):
        assert app.state.db_session_factory is factory
        assert app.state.session_manager is manager
        assert app.state.executor is executor
        assert app.state.password_executor is password_executor
        api_module.PasswordExecutor.assert_called_once_with()
        password_executor.shutdown.assert_not_awaited()
        assert app.state.auth_manager is auth_lifecycle.manager
        assert app.state.allowed_origins == frozenset(
            {"https://testserver", "http://localhost:5173"}
        )
        limiters = (
            app.state.registration_limiter,
            app.state.login_ip_limiter,
            app.state.login_username_limiter,
        )
        assert all(isinstance(limiter, api_module.RateLimiter) for limiter in limiters)
        assert len({id(limiter) for limiter in limiters}) == 3
        api_module.ThreadPoolExecutor.assert_called_once_with(max_workers=2)
        auth_lifecycle.constructor.assert_called_once_with()
        auth_lifecycle.manager.cleanup_loop.assert_called_once_with()
        await asyncio.wait_for(auth_lifecycle.started.wait(), timeout=5)
        assert len(auth_lifecycle.tasks) == 4
        assert all(not task.done() for task in auth_lifecycle.tasks)
        api_module.create_db_engine.assert_called_once_with(
            "postgresql+psycopg://localhost/test"
        )
        api_module.create_session_factory.assert_called_once_with(engine)
        api_module.SessionManager.assert_called_once_with(resources)

    assert all(task.cancelled() for task in auth_lifecycle.tasks)
    assert auth_lifecycle.stopped.is_set()
    assert order == [
        "clear",
        "shutdown",
        "password_shutdown",
        "cancel_auth_cleanup",
        "dispose",
    ]
    password_executor.shutdown.assert_awaited_once_with()
    executor.shutdown.assert_called_once_with(wait=True, cancel_futures=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_at",
    ["session_factory", "auth_manager", "password_executor", "executor", "manager"],
)
async def test_lifespan_cleans_up_resources_on_partial_startup_failure(
    monkeypatch: pytest.MonkeyPatch,
    failure_at: str,
    auth_lifecycle: SimpleNamespace,
) -> None:
    engine = SimpleNamespace(dispose=AsyncMock())
    executor = SimpleNamespace(shutdown=Mock())
    password_executor = SimpleNamespace(shutdown=AsyncMock())
    if failure_at == "auth_manager":
        auth_lifecycle.constructor.side_effect = RuntimeError("startup failed")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/test")
    monkeypatch.setattr(api_module, "load_resources", Mock(return_value=object()))
    monkeypatch.setattr(api_module, "create_db_engine", Mock(return_value=engine))
    monkeypatch.setattr(
        api_module,
        "create_session_factory",
        Mock(
            side_effect=RuntimeError("startup failed")
            if failure_at == "session_factory"
            else None,
            return_value=object(),
        ),
    )
    monkeypatch.setattr(
        api_module,
        "PasswordExecutor",
        Mock(
            side_effect=RuntimeError("startup failed")
            if failure_at == "password_executor"
            else None,
            return_value=password_executor,
        ),
    )
    monkeypatch.setattr(
        api_module,
        "ThreadPoolExecutor",
        Mock(
            side_effect=RuntimeError("startup failed")
            if failure_at == "executor"
            else None,
            return_value=executor,
        ),
    )
    monkeypatch.setattr(
        api_module,
        "SessionManager",
        Mock(
            side_effect=RuntimeError("startup failed")
            if failure_at == "manager"
            else None,
            return_value=SimpleNamespace(clear=Mock()),
        ),
    )

    async def fake_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(api_module.asyncio, "to_thread", fake_to_thread)

    with pytest.raises(RuntimeError, match="startup failed"):
        async with api_module.lifespan(FastAPI()):
            pytest.fail("lifespan should not yield after startup failure")

    engine.dispose.assert_awaited_once_with()
    if failure_at in {"session_factory", "auth_manager"}:
        assert not auth_lifecycle.tasks
        auth_lifecycle.manager.cleanup_loop.assert_not_called()
    else:
        auth_lifecycle.manager.cleanup_loop.assert_called_once_with()
        assert len(auth_lifecycle.tasks) == 4
        assert all(task.cancelled() for task in auth_lifecycle.tasks)

    if failure_at in {"executor", "manager"}:
        password_executor.shutdown.assert_awaited_once_with()
    else:
        password_executor.shutdown.assert_not_awaited()

    if failure_at == "manager":
        executor.shutdown.assert_called_once_with(wait=True, cancel_futures=True)
    else:
        executor.shutdown.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failing_cleanup", ["manager", "executor", "password_executor"]
)
async def test_lifespan_continues_cleanup_after_callback_failure(
    monkeypatch: pytest.MonkeyPatch,
    failing_cleanup: str,
    auth_lifecycle: SimpleNamespace,
) -> None:
    engine = SimpleNamespace(dispose=AsyncMock())
    manager = SimpleNamespace(clear=Mock())
    executor = SimpleNamespace(shutdown=Mock())
    password_executor = SimpleNamespace(shutdown=AsyncMock())
    if failing_cleanup == "manager":
        manager.clear.side_effect = RuntimeError("manager cleanup failed")
    elif failing_cleanup == "executor":
        executor.shutdown.side_effect = RuntimeError("executor cleanup failed")
    else:
        password_executor.shutdown.side_effect = RuntimeError(
            "password executor cleanup failed"
        )

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/test")
    monkeypatch.setattr(api_module, "load_resources", Mock(return_value=object()))
    monkeypatch.setattr(api_module, "create_db_engine", Mock(return_value=engine))
    monkeypatch.setattr(
        api_module,
        "create_session_factory",
        Mock(return_value=object()),
    )
    monkeypatch.setattr(api_module, "SessionManager", Mock(return_value=manager))
    monkeypatch.setattr(api_module, "ThreadPoolExecutor", Mock(return_value=executor))
    monkeypatch.setattr(
        api_module, "PasswordExecutor", Mock(return_value=password_executor)
    )

    async def fake_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(api_module.asyncio, "to_thread", fake_to_thread)

    with pytest.raises(RuntimeError):
        async with api_module.lifespan(FastAPI()):
            await asyncio.wait_for(auth_lifecycle.started.wait(), timeout=5)

    assert len(auth_lifecycle.tasks) == 4
    assert all(task.cancelled() for task in auth_lifecycle.tasks)
    assert auth_lifecycle.stopped.is_set()
    engine.dispose.assert_awaited_once_with()
    executor.shutdown.assert_called_once_with(wait=True, cancel_futures=True)
    password_executor.shutdown.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("origins", [None, "", "*", "null"])
async def test_lifespan_rejects_invalid_origin_configuration_before_loading_resources(
    monkeypatch: pytest.MonkeyPatch,
    origins: str | None,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/test")
    if origins is None:
        monkeypatch.delenv("ALLOWED_ORIGINS", raising=False)
    else:
        monkeypatch.setenv("ALLOWED_ORIGINS", origins)

    load_resources = Mock()
    create_db_engine = Mock()
    monkeypatch.setattr(api_module, "load_resources", load_resources)
    monkeypatch.setattr(api_module, "create_db_engine", create_db_engine)

    with pytest.raises(ValidationError) as exc_info:
        async with api_module.lifespan(FastAPI()):
            pytest.fail("lifespan should not yield with invalid configuration")

    assert exc_info.value.errors()[0]["loc"] == ("allowed_origins",)
    load_resources.assert_not_called()
    create_db_engine.assert_not_called()
