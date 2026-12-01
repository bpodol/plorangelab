"""Initialize the FastAPI application and manage shared resources.

Loads equity engine resources, initializes database and session managers,
rate limiters, and worker executors, registers API routers and middleware,
and coordinates background tasks and shutdown.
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
from plorangelab.services.session_manager import SessionManager

from .exception_handlers import handle_validation_error
from .middleware import csrf_protection
from .routers.equity_sse import router as equity_sse_router
from .routers.filters import router as filters_router
from .routers.players import router as players_router
from .routers.sessions import router as sessions_router
from .routers.users import router as users_router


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
        Load configuration and precomputed equity engine resources.
        Create the database engine and session factory.
        Create the authentication session manager and start its cleanup task.
        Create three authentication rate limiters and start their cleanup tasks.
        Create the bounded password executor.
        Create the two-worker equity executor and analysis session manager.

    Shutdown:
        Clear analysis sessions and request cancellation of unfinished jobs.
        Shut down the equity executor, cancelling queued futures and waiting
        for running workers to finish.
        Shut down the password executor, cancelling queued operations and
        waiting for running operations to finish.
        Cancel and await the rate limiter and authentication cleanup tasks.
        Dispose of the database engine.

    Resources are stored on app.state for use by API handlers. The configured
    origin allowlist is also stored there for CSRF middleware. Registered
    cleanup callbacks also run if startup fails after acquiring resources.

    Notes:
        Running equity calculations use cooperative cancellation.
        Authentication sessions and rate limiter buckets are process-local
        and held in memory for this lifespan. Password processing uses a
        separate executor shared by registration and login.
    """

    settings = Settings()
    resources = load_resources()

    async with AsyncExitStack() as stack:
        engine = create_db_engine(settings.database_url)
        stack.push_async_callback(engine.dispose)

        db_session_factory = create_session_factory(engine)

        auth_manager = AuthSessionManager()
        cleanup_task = asyncio.create_task(auth_manager.cleanup_loop())
        stack.push_async_callback(cancel_task, cleanup_task)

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

        session_manager = SessionManager(resources)
        stack.callback(session_manager.clear)

        app.state.db_session_factory = db_session_factory
        app.state.session_manager = session_manager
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

app.include_router(sessions_router)
app.include_router(players_router)
app.include_router(filters_router)
app.include_router(equity_sse_router)
app.include_router(users_router)
