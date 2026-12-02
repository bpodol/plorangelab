# Backend API architecture

## Overview

The API layer exposes **REST endpoints** for user registration, authentication, and in-memory analysis workspace, board, player-range, and filter operations, plus **HTTP submit/cancel endpoints and SSE streaming** for asynchronous equity calculations. It handles transport validation and responses; range management, filter evaluation, and equity algorithms live in the services and domain modules.

Start with this document when investigating **how an incoming request reaches application state**. For the external client contracts, see [REST API](../../api/rest.md) and [Equity SSE protocol](../../api/sse.md).

## Source map

| Source | Responsibility |
| --- | --- |
| [`main.py`](../../../src/plorangelab/api/main.py) | FastAPI application, lifespan startup/shutdown, shared equity and password executors, authentication manager, rate limiters and their cleanup tasks, database engine/session factory, router, middleware, and exception-handler registration. |
| [`middleware.py`](../../../src/plorangelab/api/middleware.py) | Application-wide origin validation for unsafe HTTP methods. |
| [`config.py`](../../../src/plorangelab/config.py) | Environment configuration, including the allowed-origin set. |
| [`dependencies.py`](../../../src/plorangelab/api/dependencies.py) | Request-scoped database sessions, authenticated identity resolution, authentication rate-limit enforcement, shared password executor resolution, authentication-owned workspace resolution, validated player slot indices, locked read/edit guards for REST. |
| [`schemas.py`](../../../src/plorangelab/api/schemas.py) | Pydantic request/response shapes and basic field validation. |
| [`exception_handlers.py`](../../../src/plorangelab/api/exception_handlers.py) | Application-wide sanitized request-validation errors. |
| [`routers/users.py`](../../../src/plorangelab/api/routers/users.py) | User registration, login, identity lookup, logout, cookie management, and HTTP error translation. |
| [`routers/workspaces.py`](../../../src/plorangelab/api/routers/workspaces.py) | Workspace creation, workspace-wide PLO mode changes, and community board updates. |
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
│   ├── three RateLimiter instances → app.state.*_limiter + cleanup tasks
│   ├── PasswordExecutor() → app.state.password_executor
│   ├── ThreadPoolExecutor(max_workers=2) → app.state.executor
│   ├── AuthSessionManager(resources) → app.state.auth_manager + cleanup task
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
├── REST routers (workspaces, players, filters)
│   └── AuthSessionDep → WorkspaceManagerDep → WorkspaceDep → RangeManager
│       └── StreetState → PlayerRange
│
└── Equity HTTP/SSE router (equity_sse.py)
    ├── POST submit/cancel → WorkspaceDep → EquityJob
    ├── GET events → AuthSessionDep + WorkspaceDep → StreamingResponse
    │   └── job snapshot/subscriber + authentication revocation/expiry
    └── start_equity_job() → application-owned executor
        └── worker → RangeManager.calculate_equity() → equity engine
```

One database engine and session factory, one `AuthSessionManager`, three independent `RateLimiter` instances, one `PasswordExecutor`, and one application-owned equity executor are shared within a FastAPI application lifespan. Each authentication session owns its own `WorkspaceManager`; each workspace has its **own mutable `RangeManager`**, initialized using shared engine resources, plus an optional current `EquityJob`.

## Application lifetime

`lifespan()` in `main.py` performs the following work:

1. Load `Settings()` (requiring `DATABASE_URL` and `ALLOWED_ORIGINS`) and prepare shared `EngineResources` with `load_resources()`.
2. Create the asynchronous database engine and session factory.
3. Construct the three authentication rate limiters and start a cleanup task for each.
4. Construct `PasswordExecutor()` (two workers, twelve outstanding jobs).
5. Construct `ThreadPoolExecutor(max_workers=2)` for equity jobs.
6. Construct `AuthSessionManager(resources)` and start its periodic cleanup task.
7. Publish the session factory, executors, authentication manager, rate limiters, and immutable allowed-origin set on `app.state`. Workspace managers are created per login, not stored globally on `app.state`.

The five routers (workspaces, players, filters, equity SSE, users), the CSRF middleware, and the custom `RequestValidationError` handler are registered at **module initialization**.

`AsyncExitStack` executes cleanup callbacks in reverse registration order, including after partial startup failures:

1. Cancel and await the authentication cleanup loop using `cancel_task()`.
2. Await `auth_manager.close()`: invalidate all remaining logins and their workspaces, request cooperative equity cancellation, and wait for tracked workspace cleanup tasks (individual failures are logged).
3. Call `executor.shutdown(wait=True, cancel_futures=True)` through `asyncio.to_thread()`.
4. Await `password_executor.shutdown()`.
5. Cancel and await the rate-limiter cleanup tasks in reverse registration order.
6. Dispose of the database engine.

Queued equity futures can be cancelled; running equity jobs stop cooperatively, while running password operations are allowed to finish. Database connections are opened lazily; startup does not probe PostgreSQL. Authentication sessions, workspace registries, rate-limit buckets, executors, jobs, progress snapshots, and subscriber callbacks are **process-local and in memory**, without cross-process synchronization or persistence.

## CSRF protection

`csrf_protection()` in `middleware.py` is registered as HTTP middleware in `main.py`. It applies to the whole application, independently of cookie presence or endpoint authentication.

For `GET`, `HEAD`, and `OPTIONS`, the middleware forwards the request without checking its origin. For any other method, it reads the `Origin` header and checks exact membership in `app.state.allowed_origins`. Missing or untrusted origins return `JSONResponse(status_code=403, content={"detail": "Invalid request origin"})` without invoking `call_next()`. Accepted requests continue normally to routing, dependency resolution, and validation.

`Settings` requires `ALLOWED_ORIGINS` at startup. Its validator splits the environment string on commas, strips surrounding whitespace, discards empty entries, and deduplicates entries into a `frozenset`. An empty result or an entry equal to `*` or `null` raises a validation error. Individual origin URL syntax is not validated or normalized; configure explicit scheme/host/port origins without paths or trailing slashes. Invalid settings prevent startup before engine resources are loaded.

This check mitigates browser-based cross-site request forgery, including login and logout CSRF. It is not CORS middleware, authentication, or authorization: non-browser callers can supply their own `Origin`. Safe-method handlers must not perform security-sensitive state changes. Workspace ownership is enforced separately by authentication and workspace dependencies.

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
    ├── AuthSessionDep → await get_auth_session() → HTTP 401 if invalid
    ├── WorkspaceManagerDep → auth_session.workspace_manager
    ├── WorkspaceDep → get_workspace(session_id)
    │   └── WorkspaceManager.get_workspace(session_id) → HTTP 404 if unavailable
    ├── editable_workspace(workspace)
    │   ├── acquire Workspace.lock
    │   └── verify workspace/owner are open and no unfinished equity job
    ├── workspace.manager.add_filter(...)
    │   └── active StreetState → PlayerRange → filter evaluator
    ├── RangeManager returns PlayerFilterSnapshot
    ├── PlayerFilterSnapshotResponse validates and serializes
    └── HTTP JSON response
```

`AuthSessionDep` validates the cookie and resolves the owning authentication session on the asyncio event loop. `WorkspaceManagerDep` returns that session's manager. `WorkspaceDep` resolves the existing workspace within it; there is no global workspace lookup. A foreign ID produces the same HTTP 404 as an unknown ID. The path parameter is still named `session_id` for compatibility.

Workspace lookup and synchronous analysis handlers run in worker threads. A successful lookup refreshes activity but does not hold the workspace lock through endpoint execution. Creation uses `WorkspaceManagerDep` directly; manager closure during creation is mapped to HTTP 401.

### Workspace guards

| Guard | Checks while holding `Workspace.lock` | REST use |
| --- | --- | --- |
| `locked_workspace(workspace)` | Workspace is not individually closed and its shared `owner_closed` event is not set; otherwise 404. | Job lookup, submission and cancellation. |
| `editable_workspace(workspace)` | Same closure checks, plus no unfinished equity job; otherwise 409. | Mode, board, player-range, and filter mutations. |

`locked_workspace()` rechecks closure because deletion or owner invalidation can occur between dependency resolution and the protected operation. Operations that already passed the guard are not forcibly interrupted. `editable_workspace()` prevents a running calculation from observing concurrent **API-mediated range mutations**; it is not an automatic thread-safety feature of `RangeManager`.

`PlayerId` validates path indices **0–5**. Pydantic validates basic constraints; domain validation happens in the services. REST routers generally translate `ValueError` to HTTP 422. The mode endpoint also translates the `RuntimeError` for a mode change with active player ranges to HTTP 409.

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

`get_auth_manager()` retrieves the shared manager from `app.state`. Asynchronous `get_auth_session()` reads the cookie and awaits `AuthSessionManager.get_session()`, raising HTTP 401 for a missing or invalid token under normal cleanup. `get_authenticated_user_id()` derives the UUID from `AuthSessionDep`; `GET /api/users/me` returns it without a database query. Registry operations remain on the event loop.

`POST /api/users/logout` awaits `auth_manager.revoke_session()` for the presented token and deletes its cookie. Invalidation is synchronous with respect to the event loop; lock-taking workspace cleanup is offloaded to a tracked worker task. Other logins remain intact. Logout normally returns HTTP 204 even without a valid session; an unexpected cleanup error may propagate before the cookie deletion response.

See [User registration](../services/README.md#user-registration), [User login](../services/README.md#user-login), [Authentication sessions](../services/README.md#authentication-sessions), and the [REST API contract](../../api/rest.md#users).

## Equity HTTP/SSE request path

The calculation API separates job submission/cancellation (HTTP POST) from updates (HTTP GET with `StreamingResponse`). The workspace keeps the current `EquityJob` even when a client disconnects.

```text
FastAPI application (api/main.py; equity-related components only)
├── startup: load_resources() → EngineResources
│   ├── PLO4/PLO5 starting-hand orderings
│   └── five-card hand-ranking tables
├── HTTP routers (workspaces, players, filters, equity SSE)
│   ├── workspace dependencies and guards
│   ├── POST equity submission
│   │   ├── validate workspace and player configuration
│   │   ├── start_equity_job() → thread pool
│   │   └── attach EquityJob to Workspace
│   ├── POST equity cancellation
│   │   └── EquityJob.cancel()
│   └── GET equity SSE stream (StreamingResponse)
│       ├── EquityJob.get_snapshot()
│       ├── subscriber notifications
│       └── progress and terminal events
└── AuthSessionManager
    └── AuthSession (per login)
        └── WorkspaceManager (per-login registry)
            └── Workspace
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

The submission handler validates the workspace, accepts at most one unfinished job, and assigns the new `EquityJob` under `Workspace.lock`. The job factory does not attach the job to its workspace. The application-owned executor runs the CPU-intensive work, separate from the FastAPI event loop.

SSE stream generation is asynchronous. A worker's subscriber callback can run on another thread, so the router uses `loop.call_soon_threadsafe()` to wake an `asyncio.Event` before yielding new status/progress. The response can send `: heartbeat` comments during idle periods. The generator also waits for `AuthSession.revoked` and limits its wait to the remaining authentication lifetime. It checks authorization before subscription and before yielding application events. Cleanup unsubscribes before awaiting cancellation of the revocation listener. When a job finishes, its future triggers a subscriber notification even without intermediate progress.

### Job lifetime versus stream lifetime

- **The workspace owns the job.** Closing an SSE connection does not itself cancel the worker.
- Revocation or expiry ends an open stream without a special terminal authentication event. Revocation also triggers workspace cleanup; expiry cleanup is lazy or periodic. Previously yielded data cannot be retracted.
- The stream reads the latest progress or final result and yields a terminal event once; clients call `EventSource.close()` after a terminal status to avoid automatic reconnection.
- Each job has **one subscriber callback** and a latest-value progress snapshot. A new subscription replaces the old one; this is not a broadcast mechanism or durable event log.
- `EventSource` handles temporary reconnects. A permanent connection error is handled by the current frontend by requesting HTTP cancellation and clearing its local reference.
- HTTP cancellation acknowledges the request with status **202**; it does not wait for worker completion. An immediate new submission can still receive **409** while the previous future is unfinished.

The stream and HTTP request contracts are specified in [Equity SSE protocol](../../api/sse.md).

## Concurrency and failure boundaries

| Mechanism | Protects or coordinates | Does not guarantee |
| --- | --- | --- |
| `WorkspaceManager.lock` | In-memory workspace registry access. | Protection of a workspace's ranges. |
| `Workspace.lock` | Workspace closed/activity checks, REST guards, job association/submission/cancellation checks. | Automatic safety for arbitrary callers mutating `RangeManager`. |
| `EquityJob.lock` | Latest progress and subscriber callback. | Isolation of the worker's referenced range manager. |
| Manager closure `threading.Event` | Invalidate all owned workspaces without registry/workspace locks. | Interrupting work that has already passed its guard. |
| Job cancellation `threading.Event` | Cooperative cancellation request. | Forced termination or immediate completion. |
| `asyncio.Event` | Wake the SSE generator on job updates or authentication revocation. | A durable queue of all progress events. |
| `loop.call_soon_threadsafe()` | Forward worker-thread notifications to the event loop safely. | Delivery of every intermediate snapshot. |

Workspace state mutations from REST are rejected while a job has an unfinished future. The equity submit endpoint also rejects starting a second unfinished job for the same workspace. However, there is **no single cross-request transaction or general-purpose lock** protecting all internal service access; non-API callers must enforce their own synchronization.

The job's `Future` can finish shortly after submission. HTTP 202 and `"status": "starting"` mean **submitted**, not necessarily still running. Cancellation signals the worker; a terminal SSE outcome follows when the job actually finishes if the stream remains authorized and connected. See [Equity SSE protocol](../../api/sse.md) for the payload fields.

## Find the relevant code

| Investigating… | Start here | Further reading |
| --- | --- | --- |
| Resource initialization or shutdown | `main.py` | [Services overview](../services/README.md) |
| Origin rejection / 403 | `middleware.py`, `config.py` | [CSRF protection](#csrf-protection) |
| Authentication rate-limit rejection / 429 | `dependencies.py`, `services/rate_limiter.py` | [Authentication rate limiting](#authentication-rate-limiting) |
| Workspace lookup / 404 / locking / 409 | `dependencies.py` | [Workspaces and equity jobs](../services/session-and-jobs.md) |
| Invalid request body or response shape | `schemas.py`, `exception_handlers.py` | [REST contract](../../api/rest.md) |
| Registration or duplicate username | `routers/users.py`, `services/users.py` | [User registration](../services/README.md#user-registration) |
| Login, cookie, current user, logout, token expiry | `routers/users.py`, `dependencies.py`, `services/auth_session_manager.py` | [Authentication sessions](../services/README.md#authentication-sessions) |
| Database session lifecycle | `dependencies.py`, `main.py` | [Database infrastructure](../database.md) |
| Board and player mutations | `routers/workspaces.py`, `routers/players.py` | [Range management](../services/range-management.md) |
| Nested filter path or coverage | `routers/filters.py` | [Range management](../services/range-management.md) and [filter-expression engine](../filter-engine.md) |
| Job submission, SSE stream, or reconnection | `routers/equity_sse.py` | [Equity SSE protocol](../../api/sse.md) |
| Progress notifications, cancellation, final result | `routers/equity_sse.py`, `services/equity_job.py` | [Workspaces and equity jobs](../services/session-and-jobs.md) |
| Equity algorithm accuracy/performance | `RangeManager.calculate_equity()` and engine | [Equity engine](../equity.md) |

## Current scope and limitations

- Five routers are registered: workspace/board REST, player REST, filter REST, equity HTTP/SSE, and users (registration/authentication). The current implementation does **not** expose REST endpoints to delete or enumerate workspaces.
- Workspace expiration is lazy: `WorkspaceManager.get_workspace()` checks a **30-minute** inactivity timeout, except while a job is unfinished. It does not run a periodic expiration sweep.
- User accounts are persisted; authentication sessions remain process-local. Durable workspace storage, distributed authentication and workspace registries, multi-worker coordination, and general broadcast subscriptions are not implemented.
- `/api/users/me` and all analysis routes require authentication. Workspace ownership is enforced per login. Origin-based CSRF protection, authentication rate limiting, and bounded password processing are implemented. Login/workspace resource limits and deployment safeguards remain necessary before public exposure.
- HTTP validation and workspace/job conflicts use HTTP errors; calculation failures are represented in the SSE event payload with `status: "failed"` and an `error` message.

## Related documentation

- [REST API contract](../../api/rest.md)
- [Equity SSE protocol](../../api/sse.md)
- [Services overview](../services/README.md)
- [Range management](../services/range-management.md)
- [Workspaces and equity jobs](../services/session-and-jobs.md)
- [Equity engine](../equity.md)
