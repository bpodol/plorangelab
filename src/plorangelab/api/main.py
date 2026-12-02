"""Initialize the FastAPI application and manage shared resources.

Load engine resources, initialize database infrastructure, authentication,
rate limiters and worker executors, and register routers and middleware.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from plorangelab.bootstrap import load_resources
from plorangelab.config import Settings
from plorangelab.db import create_db_engine, create_session_factory
from plorangelab.services.auth_session_manager import AuthSessionManager
from plorangelab.services.password_executor import PasswordExecutor
from plorangelab.services.rate_limiter import RateLimiter

from .exception_handlers import handle_validation_error
from .middleware import csrf_protection
from .routers.equity_sse import router as equity_sse_router
from .routers.filters import router as filters_router
from .routers.players import router as players_router
from .routers.users import router as users_router
from .routers.workspaces import router as workspaces_router


async def cancel_task(task: asyncio.Task[None]) -> None:
    """Request task cancellation and await its termination.

    Suppresses CancelledError; other task failures propagate.
    """

    task.cancel()

    try:
        await task
    except asyncio.CancelledError:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize shared resources and release them on application shutdown.

    Startup:
        Load configuration and shared precomputed equity engine resources.
        Create the database engine and session factory.
        Create three authentication rate limiters and start their cleanup tasks.
        Create the bounded password executor and two-worker equity executor.
        Create the authentication manager and start its cleanup task. Each login
        creates its own workspace manager using the shared engine resources.

    Shutdown:
        Cancel and await the authentication cleanup task.
        Close authentication sessions and their workspaces, requesting cancellation
        of unfinished equity jobs and awaiting tracked workspace cleanup tasks.
        Shut down the equity executor, cancelling queued futures and waiting
        for running workers to finish.
        Shut down the password executor, then cancel and await rate limiter
        cleanup tasks. Dispose of the database engine.

    Resources and the CSRF origin allowlist are stored on app.state. Registered
    cleanup callbacks also run if startup fails after acquiring resources.
    Authentication sessions, workspaces and rate limiter buckets are process-local.
    Running equity calculations use cooperative cancellation.
    """

    settings = Settings()
    resources = load_resources()

    async with AsyncExitStack() as stack:
        engine = create_db_engine(settings.database_url)
        stack.push_async_callback(engine.dispose)

        db_session_factory = create_session_factory(engine)

        registration_limiter = RateLimiter(
            capacity=3,
            refill_rate=1 / 60,
        )

        login_ip_limiter = RateLimiter(
            capacity=10,
            refill_rate=5 / 60,
        )

        login_username_limiter = RateLimiter(
            capacity=5,
            refill_rate=1 / 60,
        )

        for limiter in (
            registration_limiter,
            login_ip_limiter,
            login_username_limiter,
        ):
            cleanup_task = asyncio.create_task(limiter.cleanup_loop())
            stack.push_async_callback(cancel_task, cleanup_task)

        password_executor = PasswordExecutor()
        stack.push_async_callback(password_executor.shutdown)

        executor = ThreadPoolExecutor(max_workers=2)
        stack.push_async_callback(
            asyncio.to_thread,
            executor.shutdown,
            wait=True,
            cancel_futures=True,
        )

        auth_manager = AuthSessionManager(resources)
        stack.push_async_callback(auth_manager.close)
        cleanup_task = asyncio.create_task(auth_manager.cleanup_loop())
        stack.push_async_callback(cancel_task, cleanup_task)

        app.state.db_session_factory = db_session_factory
        app.state.executor = executor
        app.state.auth_manager = auth_manager
        app.state.allowed_origins = settings.allowed_origins
        app.state.registration_limiter = registration_limiter
        app.state.login_ip_limiter = login_ip_limiter
        app.state.login_username_limiter = login_username_limiter
        app.state.password_executor = password_executor

        yield


app = FastAPI(lifespan=lifespan)

app.middleware("http")(csrf_protection)

app.add_exception_handler(
    RequestValidationError,
    handle_validation_error,
)

app.include_router(workspaces_router)
app.include_router(players_router)
app.include_router(filters_router)
app.include_router(equity_sse_router)
app.include_router(users_router)
