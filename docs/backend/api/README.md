# Backend API architecture

## Overview

The API layer exposes **REST endpoints** for user registration, authentication, and in-memory analysis session, board, player-range, and filter operations, plus **HTTP submit/cancel endpoints and SSE streaming** for asynchronous equity calculations. It handles transport validation and responses; range management, filter evaluation, and equity algorithms live in the services and domain modules.

Start with this document when investigating **how an incoming request reaches application state**. For the external client contracts, see [REST API](../../api/rest.md) and [Equity SSE protocol](../../api/sse.md).

## Source map

| Source | Responsibility |
| --- | --- |
| [`main.py`](../../../src/plorangelab/api/main.py) | FastAPI application, lifespan startup/shutdown, shared equity and password executors, authentication manager, rate limiters and their cleanup tasks, database engine/session factory, router, middleware, and exception-handler registration. |
| [`middleware.py`](../../../src/plorangelab/api/middleware.py) | Application-wide origin validation for unsafe HTTP methods. |
| [`config.py`](../../../src/plorangelab/config.py) | Environment configuration, including the allowed-origin set. |
| [`dependencies.py`](../../../src/plorangelab/api/dependencies.py) | Request-scoped database sessions, authenticated identity resolution, authentication rate-limit enforcement, shared password executor resolution, analysis session resolution, validated player slot indices, locked read/edit guards for REST. |
| [`schemas.py`](../../../src/plorangelab/api/schemas.py) | Pydantic request/response shapes and basic field validation. |
| [`exception_handlers.py`](../../../src/plorangelab/api/exception_handlers.py) | Application-wide sanitized request-validation errors. |
| [`routers/users.py`](../../../src/plorangelab/api/routers/users.py) | User registration, login, identity lookup, logout, cookie management, and HTTP error translation. |
| [`routers/sessions.py`](../../../src/plorangelab/api/routers/sessions.py) | Session creation, session-wide PLO mode changes, and community board updates. |
| [`routers/players.py`](../../../src/plorangelab/api/routers/players.py) | Add, replace, and remove player ranges. |
| [`routers/filters.py`](../../../src/plorangelab/api/routers/filters.py) | Create, activate, clear, and delete filters/groups. |
| [`routers/equity_sse.py`](../../../src/plorangelab/api/routers/equity_sse.py) | HTTP job submission/cancellation and asynchronous SSE event streaming. |
| [`services/equity_job.py`](../../../src/plorangelab/services/equity_job.py) | Worker submission, job status, latest progress, cancellation and subscriber notifications (service layer). |

```text
FastAPI app (main.py)
├── lifespan
│   ├── Settings() → DATABASE_URL + ALLOWED_ORIGINS
│   ├── load_resources() → EngineResources
│   ├── create_db_engine() → create_session_factory() → app.state.db_session_factory
│   ├── AuthSessionManager → app.state.auth_manager + cleanup task
│   ├── three RateLimiter instances → app.state.*_limiter + cleanup tasks
│   ├── PasswordExecutor() → app.state.password_executor
│   ├── ThreadPoolExecutor(max_workers=2) → app.state.executor
│   ├── SessionManager(resources) → app.state.session_manager
│   └── settings.allowed_origins → app.state.allowed_origins
│
├── HTTP middleware (csrf_protection) → origin check / HTTP 403
├── Users router
│   ├── registration/login rate-limit dependencies → RateLimiter / HTTP 429
│   ├── DbSession → register_user()/login() → PostgreSQL
│   ├── PasswordExecutorDep → register_user()/login() → password worker pool / HTTP 503
│   └── AuthManager → login/me/logout → AuthSessionManager
├── RequestValidationError handler → sanitized HTTP 422
│
├── REST routers (sessions, players, filters)
│   └── dependencies.py → Session → RangeManager
│       └── StreetState → PlayerRange
│
└── Equity HTTP/SSE router (equity_sse.py)
    ├── POST submit/cancel → Session → EquityJob
    ├── GET events → StreamingResponse → job snapshot/subscriber
    └── start_equity_job() → application-owned executor
        └── worker → RangeManager.calculate_equity() → equity engine
```

One database engine and session factory, one `SessionManager`, one `AuthSessionManager`, three independent `RateLimiter` instances, one `PasswordExecutor`, and one application-owned equity executor are shared within a FastAPI application lifespan. Each analysis session has its **own mutable `RangeManager`**, initialized using shared engine resources, plus an optional current `EquityJob`.

## Application lifetime

`lifespan()` in `main.py` performs the following work:

1. Load `Settings()` (requiring `DATABASE_URL` and `ALLOWED_ORIGINS`) and call `load_resources()` to prepare equity-engine resources.
2. Create the asynchronous database engine and session factory.
3. Construct `AuthSessionManager` and start its periodic cleanup loop as an asyncio task.
4. Construct the three authentication rate limiters and start a separate cleanup task for each.
5. Construct `PasswordExecutor()` with its defaults (two workers, twelve outstanding jobs) and register its asynchronous shutdown callback.
6. Construct `ThreadPoolExecutor(max_workers=2)` for equity jobs.
7. Construct `SessionManager(resources)`.
8. Publish the session factory, both executors, session manager, authentication manager, rate limiters, and immutable allowed-origin set on `app.state`.

The five routers (sessions, players, filters, equity SSE, users), the CSRF middleware, and the custom `RequestValidationError` handler are registered at **module initialization**, separately from the lifespan context.

`AsyncExitStack` registers resource cleanup as resources are acquired and executes callbacks in reverse order, including when startup fails after a callback has been registered. Shutdown calls `session_manager.clear()` to close registered analysis sessions and **request** cancellation of their unfinished jobs, then calls `executor.shutdown(wait=True, cancel_futures=True)` through `asyncio.to_thread()`, then awaits `password_executor.shutdown()`, then cancels and awaits the three rate-limiter cleanup tasks in reverse registration order, then the authentication cleanup task, using `cancel_task()`, then disposes the database engine. Queued futures can be cancelled; running equity jobs use cooperative cancellation, while running password operations are allowed to finish. Database connections are opened lazily; startup does not probe PostgreSQL.

The authentication and analysis session registries, rate-limit buckets, password executor, equity jobs, progress snapshots, and SSE subscriber callbacks are **process-local and in memory**. The current implementation does not provide persistence or cross-process synchronization for these objects.

## CSRF protection

`csrf_protection()` in `middleware.py` is registered as HTTP middleware in `main.py`. It applies to the whole application, independently of cookie presence or endpoint authentication.

For `GET`, `HEAD`, and `OPTIONS`, the middleware forwards the request without checking its origin. For any other method, it reads the `Origin` header and checks exact membership in `app.state.allowed_origins`. Missing or untrusted origins return `JSONResponse(status_code=403, content={"detail": "Invalid request origin"})` without invoking `call_next()`. Accepted requests continue normally to routing, dependency resolution, and validation.

`Settings` requires `ALLOWED_ORIGINS` at startup. Its validator splits the environment string on commas, strips surrounding whitespace, discards empty entries, and deduplicates entries into a `frozenset`. An empty result or an entry equal to `*` or `null` raises a validation error. Individual origin URL syntax is not validated or normalized; configure explicit scheme/host/port origins without paths or trailing slashes. Invalid settings prevent startup before engine resources are loaded.

This check mitigates browser-based cross-site request forgery, including login and logout CSRF. It is not CORS middleware, authentication, or authorization: non-browser callers can supply their own `Origin`. Safe-method handlers must not perform security-sensitive state changes. Analysis-session ownership and additional authentication hardening remain separate concerns.

The client-facing contract is documented in [REST API](../../api/rest.md#request-origin-policy).

## Authentication rate limiting

`routers/users.py` attaches asynchronous rate-limit dependencies to the registration and login endpoints. The API chooses keys, consumes tokens, and translates rejection into HTTP errors; the reusable [`RateLimiter`](../services/README.md#rate-limiting) owns the token bucket algorithm and state.

`main.py` creates three independent instances with the following policies, currently defined in code rather than environment settings:

| `app.state` attribute | Key | Capacity | Refill rate (tokens/second) |
| --- | --- | ---: | ---: |
| `registration_limiter` | Client IP | 3 | `1 / 60` |
| `login_ip_limiter` | Client IP | 10 | `5 / 60` |
| `login_username_limiter` | Lowercase username | 5 | `1 / 60` |

`get_client_ip()` uses `request.client.host` and raises HTTP 400 if client information is absent. It does not parse forwarding headers itself. Behind a reverse proxy, configure the ASGI server to trust only the intended proxy addresses when interpreting forwarded client information. Incorrect trust settings can make IP-based limits ineffective or cause unrelated clients to share a bucket.

`enforce_registration_rate_limit()` checks the registration IP bucket. `enforce_login_rate_limit()` checks the login IP bucket first, then the normalized username bucket from `LoginRequest`. The IP rejection short-circuits the second check. A username rejection does not refund the IP token. All admitted attempts consume capacity regardless of the subsequent service outcome. The asynchronous dependencies execute the synchronous limiter operations on the application event loop, without suspending between login's two checks.

`enforce_rate_limit()` raises HTTP 429 with `detail="Too many requests"` and `Retry-After` set to `ceil(retry_after)` when acquisition fails. These dependencies prevent endpoint execution and password work on rejection, but do not limit all application requests or the total number of simultaneous password operations. CSRF middleware runs before dependencies; `/me` and `/logout` have no rate-limit dependencies. The registration dependency can consume a token before body-field validation succeeds, whereas login's dependency requires a validated `LoginRequest`.

The limits apply per application process, reset on restart, and do not cap the number of distinct stored keys. The username policy also permits one caller to temporarily exhaust another account's login allowance. These are deployment and abuse-prevention limitations, not a distributed or comprehensive denial-of-service defense. See the [REST rate-limit contract](../../api/rest.md#authentication-rate-limits) for client-visible behavior.

## Password-processing capacity

`get_password_executor()` retrieves the shared executor from `app.state`; `PasswordExecutorDep` injects that reference into registration and login. The dependency itself does not submit work. The asynchronous user services submit hashing and verification on the owning event loop, using a worker pool separate from the equity executor and the event loop's default executor.

Both user routes catch `PasswordExecutorFullError` and return HTTP 503 with `detail="Authentication service temporarily unavailable"`. There is no `Retry-After` header for this error. Rate-limit tokens have already been consumed and are not refunded. Registration is rejected before opening its database transaction; login is rejected after its lookup transaction has ended. No account or new authentication session is created by a rejected operation.

The limit applies across registration and login in one application process, not across multiple server processes. See [bounded password processing](../services/README.md#bounded-password-processing) for accounting and cancellation, and the [REST capacity contract](../../api/rest.md#password-processing-capacity) for client-visible behavior.

## REST request path

A typical filter mutation follows this path:

```text
Client
├── csrf_protection() → reject untrusted unsafe requests with HTTP 403
└── routers/filters.py (if accepted)
    ├── FastAPI parses path, query, and JSON body
    ├── dependencies.get_session()
    │   └── SessionManager.get_session(session_id)
    ├── editable_session(session)
    │   ├── acquire Session.lock
    │   └── verify session is open and no unfinished equity job
    ├── session.manager.add_filter(...)
    │   └── active StreetState
    │       └── PlayerRange
    │           └── filter evaluator
    ├── RangeManager returns PlayerFilterSnapshot
    ├── PlayerFilterSnapshotResponse validates and serializes
    └── HTTP JSON response
```

`SessionDep` resolves an existing session through `SessionManager.get_session()`. A missing or expired session produces **HTTP 404**. Successful resolution refreshes session activity, but does **not** hold the lock until the endpoint returns; the endpoint explicitly enters a context manager to do that.

### Session guards

| Guard | Checks while holding `Session.lock` | REST use |
| --- | --- | --- |
| `locked_session(session)` | Session is not closed; otherwise 404. | Available for protected reads; the removed filter-read routes no longer use it. |
| `editable_session(session)` | Same closed check, plus no unfinished equity job; otherwise 409. | Mode, board, player-range, and filter mutations. |

`locked_session()` rechecks `session.closed` because deletion can occur between dependency resolution and the protected operation. `editable_session()` also prevents a running equity calculation from observing concurrent **API-mediated range mutations**. This is a convention enforced at these API entry points, not an automatic thread-safety feature of `RangeManager`.

`PlayerId` validates path indices **0–5**. Pydantic models validate fields and simple constraints; deeper checks such as card notation, filter expressions, invalid group paths, and range availability happen in the services. The REST routers generally convert service `ValueError` exceptions to HTTP 422. The mode endpoint also converts the `RuntimeError` raised when attempting to change mode with active player ranges into HTTP 409.

### Snapshot responses

Adding or replacing a player range (`PUT /api/sessions/{session_id}/players/{player_id}`) returns `PlayerFilterSnapshotResponse` for the affected player, including any automatically generated filters for the active postflop street.

Filter and group mutations also return `PlayerFilterSnapshotResponse` for the affected player.

Board changes return `BoardResponse` containing six slot-aligned player snapshots. Occupied slots contain `PlayerFilterSnapshotResponse` objects, while empty slots contain `null`. A newly created postflop street generates filters before its snapshot is returned; a reused compatible street retains its existing filter tree.

`RangeManager` constructs the service-level `PlayerFilterSnapshot` independently of HTTP. The API layer uses Pydantic response models to validate and serialize these snapshots into JSON.

See [REST API](../../api/rest.md) for the response fields and examples.

### User registration and authentication request paths

`POST /api/users` applies the registration IP rate limit, validates `RegisterUserRequest` and resolves `DbSession` through `get_db_session()`. The dependency yields and closes a request-scoped `AsyncSession`; it does not commit. The router passes the username, the original password from `SecretStr.get_secret_value()`, and the injected `PasswordExecutorDep` instance to `register_user()`. The service normalizes the username, hashes the password, and owns the database transaction. The router translates `UsernameAlreadyExistsError` into HTTP 409 and returns an empty HTTP 201 on success.

The application-wide `RequestValidationError` handler returns HTTP 422 with an allowlist of `type`, `loc`, and `msg` for each validation error. It omits raw `input` and `ctx` fields. Invalid requests do not invoke the endpoint or service, although dependencies may already have been resolved. Custom validators must not include secrets in messages or error locations. `SecretStr` alone does not protect raw invalid input.

`POST /api/users/login` validates `LoginRequest`, applies the IP and username rate limits, resolves `DbSession`, `AuthManager`, and `PasswordExecutorDep`, and passes the original credentials and shared executor to `login()`. The service reads the account and verifies the password outside its database transaction. The router maps `InvalidCredentialsError` to HTTP 401; success returns an empty HTTP 200 and an opaque `session_token` cookie with `HttpOnly`, `Secure`, `SameSite=lax`, `Path=/`, and a maximum age matching `SESSION_TTL`.

`get_auth_manager()` retrieves the shared manager from `app.state`. The asynchronous `get_authenticated_user_id()` dependency reads the optional cookie, resolves it through `get_user_id()`, and raises HTTP 401 when missing or invalid. The manager's state operations are invoked from the event loop; the synchronous dependency merely returns its reference. `AuthenticatedUserId` exposes the resolved UUID to `GET /api/users/me`, which returns `CurrentUserResponse` without a database query.

`POST /api/users/logout` optionally revokes the presented token and deletes the cookie using the same path and security attributes. It returns HTTP 204 even without a valid session. It does not require the authenticated-user dependency or database access.

See [User registration](../services/README.md#user-registration), [User login](../services/README.md#user-login), [Authentication sessions](../services/README.md#authentication-sessions), and the [REST API contract](../../api/rest.md#users).

## Equity HTTP/SSE request path

The calculation API separates job submission/cancellation (HTTP POST) from updates (HTTP GET with `StreamingResponse`). The session keeps the current `EquityJob` even when a client disconnects.

```text
FastAPI application (api/main.py; equity-related components only)
├── startup: load_resources() → EngineResources
│   ├── PLO4/PLO5 starting-hand orderings
│   └── five-card hand-ranking tables
├── HTTP routers (sessions, players, filters, equity SSE)
│   ├── session dependencies and guards
│   ├── POST equity submission
│   │   ├── validate session and player configuration
│   │   ├── start_equity_job() → thread pool
│   │   └── attach EquityJob to Session
│   ├── POST equity cancellation
│   │   └── EquityJob.cancel()
│   └── GET equity SSE stream (StreamingResponse)
│       ├── EquityJob.get_snapshot()
│       ├── subscriber notifications
│       └── progress and terminal events
└── SessionManager (in-memory registry)
    └── Session
        ├── RangeManager (mode, active street, street states)
        │   └── _streets: dict[Street, StreetState]
        │       └── StreetState (board + six player slots)
        │           └── PlayerRange | None
        └── EquityJob | None
            ├── Future[EquityResult]
            ├── cancellation event
            └── progress snapshots and subscriber

Equity calculation worker
└── RangeManager.calculate_equity()
    └── equity.compute_equity()
        ├── encoded weighted ranges and board
        ├── hand-ranking tables
        └── exact enumeration or Monte Carlo
```

The submission handler validates the session, accepts at most one unfinished job, and assigns the new `EquityJob` under `Session.lock`. The job factory does not attach the job to its session. The application-owned executor runs the CPU-intensive work, separate from the FastAPI event loop.

SSE stream generation is asynchronous. A worker's subscriber callback can run on another thread, so the router uses `loop.call_soon_threadsafe()` to wake an `asyncio.Event` before yielding new status/progress. The response can send `: heartbeat` comments during idle periods. When a job finishes, its future triggers a subscriber notification even without intermediate progress.

### Job lifetime versus stream lifetime

- **The session owns the job.** Closing an SSE connection does not itself cancel the worker.
- The stream reads the latest progress or final result and yields a terminal event once; clients call `EventSource.close()` after a terminal status to avoid automatic reconnection.
- Each job has **one subscriber callback** and a latest-value progress snapshot. A new subscription replaces the old one; this is not a broadcast mechanism or durable event log.
- `EventSource` handles temporary reconnects. A permanent connection error is handled by the current frontend by requesting HTTP cancellation and clearing its local reference.
- HTTP cancellation acknowledges the request with status **202**; it does not wait for worker completion. An immediate new submission can still receive **409** while the previous future is unfinished.

The stream and HTTP request contracts are specified in [Equity SSE protocol](../../api/sse.md).

## Concurrency and failure boundaries

| Mechanism | Protects or coordinates | Does not guarantee |
| --- | --- | --- |
| `SessionManager.lock` | In-memory session registry access. | Protection of a session's ranges. |
| `Session.lock` | Session closed/activity checks, REST guards, job association/submission/cancellation checks. | Automatic safety for arbitrary callers mutating `RangeManager`. |
| `EquityJob.lock` | Latest progress and subscriber callback. | Isolation of the worker's referenced range manager. |
| `threading.Event` | Cooperative cancellation request. | Forced termination or immediate completion. |
| `asyncio.Event` | Wake the SSE response generator when progress or terminal state changes. | A durable queue of all progress events. |
| `loop.call_soon_threadsafe()` | Forward worker-thread notifications to the event loop safely. | Delivery of every intermediate snapshot. |

Session state mutations from REST are rejected while a job has an unfinished future. The equity submit endpoint also rejects starting a second unfinished job for the same session. However, there is **no single cross-request transaction or general-purpose lock** protecting all internal service access; non-API callers must enforce their own synchronization.

The job's `Future` can finish shortly after submission. HTTP 202 and `"status": "starting"` mean **submitted**, not necessarily still running. Cancellation signals the worker; a terminal SSE outcome follows when the job actually finishes. See [Equity SSE protocol](../../api/sse.md) for the payload fields.

## Find the relevant code

| Investigating… | Start here | Further reading |
| --- | --- | --- |
| Resource initialization or shutdown | `main.py` | [Services overview](../services/README.md) |
| Origin rejection / 403 | `middleware.py`, `config.py` | [CSRF protection](#csrf-protection) |
| Authentication rate-limit rejection / 429 | `dependencies.py`, `services/rate_limiter.py` | [Authentication rate limiting](#authentication-rate-limiting) |
| Session lookup / 404 / locking / 409 | `dependencies.py` | [Sessions and equity jobs](../services/session-and-jobs.md) |
| Invalid request body or response shape | `schemas.py`, `exception_handlers.py` | [REST contract](../../api/rest.md) |
| Registration or duplicate username | `routers/users.py`, `services/users.py` | [User registration](../services/README.md#user-registration) |
| Login, cookie, current user, logout, token expiry | `routers/users.py`, `dependencies.py`, `services/auth_session_manager.py` | [Authentication sessions](../services/README.md#authentication-sessions) |
| Database session lifecycle | `dependencies.py`, `main.py` | [Database infrastructure](../database.md) |
| Board and player mutations | `routers/sessions.py`, `routers/players.py` | [Range management](../services/range-management.md) |
| Nested filter path or coverage | `routers/filters.py` | [Range management](../services/range-management.md) and [filter-expression engine](../filter-engine.md) |
| Job submission, SSE stream, or reconnection | `routers/equity_sse.py` | [Equity SSE protocol](../../api/sse.md) |
| Progress notifications, cancellation, final result | `routers/equity_sse.py`, `services/equity_job.py` | [Sessions and equity jobs](../services/session-and-jobs.md) |
| Equity algorithm accuracy/performance | `RangeManager.calculate_equity()` and engine | [Equity engine](../equity.md) |

## Current scope and limitations

- Five routers are registered: session/board REST, player REST, filter REST, equity HTTP/SSE, and users (registration/authentication). The current implementation does **not** expose REST endpoints to delete or enumerate sessions.
- Session expiration is lazy: `SessionManager.get_session()` checks a **30-minute** inactivity timeout, except while a job is unfinished. It does not run a periodic expiration sweep.
- User accounts are persisted; authentication sessions remain process-local. Durable analysis-session storage, a distributed session registry, multi-worker coordination, and general broadcast subscriptions are not implemented.
- `/api/users/me` requires authentication, but analysis routes do not require it or enforce user ownership. Origin-based CSRF protection, authentication rate limiting, and bounded password processing are implemented. This intermediate implementation is not ready for public deployment without appropriate access controls and deployment safeguards.
- HTTP validation and session/job conflicts use HTTP errors; calculation failures are represented in the SSE event payload with `status: "failed"` and an `error` message.

## Related documentation

- [REST API contract](../../api/rest.md)
- [Equity SSE protocol](../../api/sse.md)
- [Services overview](../services/README.md)
- [Range management](../services/range-management.md)
- [Sessions and equity jobs](../services/session-and-jobs.md)
- [Equity engine](../equity.md)
