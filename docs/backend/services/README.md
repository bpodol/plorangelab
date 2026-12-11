# Backend services

## Start here

The services layer connects the application's **in-memory workspace lifecycle**, **player-range state**, **filtering**, **equity computation**, **user registration and authentication**, **rate limiting**, and **bounded password processing**. It delegates domain algorithms to the encoder, filter-expression engine, and equity engine.

This page is a **navigation map**: use it to find which component owns a behavior, then follow the subsystem document or source file for details.

## Service map

```text
AuthSessionManager (auth_session_manager.py)
`-- AuthSession (one per login)
    `-- WorkspaceManager (workspace_manager.py)
        `-- Workspace
            |-- RangeManager (range_manager.py)
            |   |-- mode: PLO4 | PLO5
            |   |-- _active_street: Street
            |   `-- _streets: dict[Street, StreetState]
            |       `-- StreetState
            |           |-- board: Board | None
            |           `-- ranges[0..5]: PlayerRange | None
            |               `-- PlayerRange (player_range.py)
            `-- EquityJob | None (equity_job.py)
                |-- Future
                |-- cancellation event
                `-- latest progress + subscriber

EquityJob worker --calls--> RangeManager.calculate_equity()
                              `--> equity engine

register_user() (users.py)
|-- PasswordExecutor -> security/passwords.py (password hashing)
`-- db/repositories/users.py (user insertion)
    `-- PostgreSQL

login() (users.py)
|-- db/repositories/users.py (user lookup)
|-- PasswordExecutor -> security/passwords.py (password verification)
`-- AuthSessionManager (auth_session_manager.py)
    `-- in-memory authentication sessions

RateLimiter (rate_limiter.py)
`-- per-key TokenBucket state

PasswordExecutor (password_executor.py)
`-- dedicated ThreadPoolExecutor + outstanding-job accounting
```

Each workspace owns a `RangeManager`. The workspace may also reference a job created with `start_equity_job()`. The application caller attaches and coordinates that job; it is **not automatically registered by the job factory**.

The `ThreadPoolExecutor` used for equity jobs is supplied by the caller and is not owned by the service layer. `PasswordExecutor` owns a separate internal thread pool; the application owns its lifecycle.

## Find the right component

| Investigating… | Start with | Source |
| --- | --- | --- |
| User registration, username normalization, duplicate detection | [User registration](#user-registration) | [`users.py`](../../../src/plorangelab/services/users.py) |
| Credential verification and login | [User login](#user-login) | [`users.py`](../../../src/plorangelab/services/users.py) |
| Authentication token issuance, expiry, revocation | [Authentication sessions](#authentication-sessions) | [`auth_session_manager.py`](../../../src/plorangelab/services/auth_session_manager.py) |
| Password job admission, cancellation and shutdown | [Bounded password processing](#bounded-password-processing) | [`password_executor.py`](../../../src/plorangelab/services/password_executor.py) |
| Token bucket admission and cleanup | [Rate limiting](#rate-limiting) | [`rate_limiter.py`](../../../src/plorangelab/services/rate_limiter.py) |
| Workspace creation, inactivity, deletion, cleanup | [Workspaces and equity jobs](workspace-and-jobs.md) | [`workspace_manager.py`](../../../src/plorangelab/services/workspace_manager.py) |
| Job submission, status, cancellation, progress notifications | [Workspaces and equity jobs](workspace-and-jobs.md) | [`equity_job.py`](../../../src/plorangelab/services/equity_job.py) |
| Adding/removing players, changing the shared board, invoking equity | [Range management](range-management.md) | [`range_manager.py`](../../../src/plorangelab/services/range_manager.py) |
| Flop/turn/river state reuse, range carryover, board blockers | [Range management](range-management.md) | [`range_manager.py`](../../../src/plorangelab/services/range_manager.py) |
| Generated filter installation, filter groups, activation, weighted coverage, selected ranges | [Range management](range-management.md) | [`player_range.py`](../../../src/plorangelab/services/player_range.py) |

## Follow a calculation through the code

A useful investigation path is:

1. **Find the workspace.** Resolve the authentication session, then look up the workspace in its `WorkspaceManager`. Each workspace has its own `RangeManager`.
2. **Prepare ranges.** `RangeManager` manages the shared PLO mode, all existing street states, and six player slots per street. Each occupied slot holds a `PlayerRange` responsible for that street's current filtered range. New postflop street states install automatically generated filter definitions without activating them.
3. **Start work.** The caller invokes `start_equity_job()` with a `RangeManager` and an existing executor. The worker calls `RangeManager.calculate_equity()`.
4. **Compute.** `calculate_equity()` gathers occupied players' current ranges and calls the equity engine.
5. **Report results.** `EquityJob` retains the latest progress snapshot and notifies one subscriber; its `Future` holds the final result or exception.
6. **Clean up.** `WorkspaceManager` can expire a workspace on lookup or delete it explicitly, requesting cancellation for an unfinished associated job.

The sequence describes the **service-level flow**. Workspace-job association, API routing, SSE delivery, and executor creation are responsibilities of code outside the workspace and equity-job service modules.

## User registration

`services/users.py` coordinates account creation independently of HTTP. The caller supplies a validated username, plaintext password, an `AsyncSession` without an active transaction, and the shared `PasswordExecutor`.

1. Hash the password using `await password_executor.submit(hash_password, password)` before opening the session transaction. If admission fails, `PasswordExecutorFullError` propagates without creating a user.
2. Convert the username to lowercase, enter `async with session.begin()`, and call the user repository's `create_user()` with the encoded hash. The repository adds and flushes the ORM object.
3. Exit the transaction context, committing on success, and return the persisted `User`. If an exception occurs inside the context, the transaction is rolled back.
4. Outside the transaction context, translate a SQLAlchemy `IntegrityError` only when its original Psycopg exception is `UniqueViolation` for `uq_users_username`. Raise `UsernameAlreadyExistsError` with the original exception as its cause. Other failures propagate.

PostgreSQL enforces username uniqueness. Lowercase storage makes registrations through this service case-insensitive; direct database or repository writes are not normalized. The API translates the business exception into HTTP 409.

[`security/passwords.py`](../../../src/plorangelab/security/passwords.py) uses a shared `argon2-cffi` `PasswordHasher` with its default Argon2id parameters. `hash_password()` generates a fresh random salt and returns the entire encoded hash, including algorithm parameters and salt. `verify_password()` returns `True` for a match and `False` for `VerifyMismatchError`; malformed hashes and unexpected verification failures propagate. Passwords are not stripped or case-normalized.

Registration does not authenticate a user, create an authentication session, or create a workspace.

See [Database infrastructure](../database.md#request-scoped-sessions-and-transaction-ownership) for transaction ownership and [REST API](../../api/rest.md#register-user) for the HTTP contract.

## User login

`login()` in `services/users.py` authenticates credentials and returns a new opaque authentication token. Like registration, it expects an `AsyncSession` without an active transaction and the shared `PasswordExecutor`. The configured session factory uses `expire_on_commit=False`, allowing the service to read the loaded user attributes after the lookup transaction ends.

1. Normalize the username to lowercase and retrieve the user through `get_user_by_username()` inside `async with session.begin()`.
2. After the transaction has ended, select the stored password hash if the user exists, or `DUMMY_PASSWORD_HASH` otherwise. The dummy hash is generated once at module import with the same hasher.
3. Verify the original password using `await password_executor.submit(verify_password, password, password_hash)`. No database transaction is held during password verification. Performing a hash verification for unknown usernames reduces credential-lookup timing differences; it does not guarantee identical response times.
4. Raise `InvalidCredentialsError` if the user is missing or verification returns `False`, even when the submitted password matches the dummy hash. Unexpected database or verification errors propagate.
5. Only after successful verification of an existing account, call `AuthSessionManager.create_session(user.id)` and return the raw token. The router owns cookie creation and translates invalid credentials into HTTP 401.

Both request-path hashing and verification use the [bounded password executor](#bounded-password-processing), not the default or equity executor. If verification admission fails, `PasswordExecutorFullError` propagates without creating an authentication session. The router maps overload to HTTP 503.

Origin-based CSRF protection is enforced by the [API middleware](../api/README.md#csrf-protection), and authentication rate limiting by [API dependencies](../api/README.md#authentication-rate-limiting), not the user service.

## Authentication sessions

`AuthSessionManager(resources)` owns the process-local registry of authenticated identities and their workspace managers. It is confined to one asyncio event loop. SQLAlchemy database sessions are unrelated.

```text
AuthSessionManager
|-- _cleanup_tasks: set[asyncio.Task[None]]
`-- _sessions: dict[bytes, AuthSession]
    |-- key: SHA-256 digest of bearer token
    `-- AuthSession (frozen dataclass)
        |-- user_id: UUID
        |-- created_at: UTC datetime
        |-- expires_at: UTC datetime
        |-- revoked: asyncio.Event
        `-- workspace_manager: WorkspaceManager
            `-- independent workspace registry
```

| Operation | Contract |
| --- | --- |
| `create_session(user_id)` | Generate a token with `secrets.token_urlsafe(32)`, store its SHA-256 digest, create an independent workspace manager, and return the raw token. Reject creation after manager closure. |
| `await get_session(token)` | Return a valid `AuthSession`, or `None` for unknown or expired tokens after normal cleanup. |
| `await get_user_id(token)` | Convenience wrapper returning the authenticated UUID or `None`. |
| `await revoke_session(token)` | Invalidate the matching login and await its workspace cleanup; unknown tokens are ignored. |
| `await remove_expired_sessions()` | Invalidate entries with `expires_at <= now` and await their cleanup tasks. |
| `cleanup_loop()` | Sleep for `CLEANUP_INTERVAL` (3,600 seconds), remove expired entries, and repeat until cancelled. |
| `await close()` | Reject new logins, invalidate all remaining sessions, and await outstanding cleanup tasks. |

The fixed lifetime (`SESSION_TTL`) is 24 hours from creation, measured using UTC wall-clock timestamps. Lookups do not refresh it. Every login owns a separate set of workspaces, including different logins of the same account. Workspace IDs are resolved only within the current login's manager. Authentication lookup does not re-query PostgreSQL.

Revocation and expiration cleanup remove the token digest from the registry, set the workspace manager's shared closure event and set `AuthSession.revoked` before yielding to the event loop. `asyncio.to_thread()` then runs workspace cleanup without blocking the event loop on registry or workspace locks. Cleanup tasks are retained in `_cleanup_tasks`, shielded from cancellation of the awaiting request, and removed by a done callback that logs failures. Periodic cleanup and shutdown use `gather(..., return_exceptions=True)` so a failed cleanup does not prevent waiting for the others. A direct revocation or expired-token lookup can still propagate a cleanup failure. Shutdown itself is not shielded against external cancellation.

SSE streams observe the revocation event and the fixed expiry deadline directly. Actual removal and cancellation for expired logins occur on authentication lookup or the periodic sweep, not necessarily at the exact expiry instant. Work already admitted may finish before cleanup takes its workspace lock. Equity cancellation is cooperative, not immediate worker termination.

Only token digests are retained as registry keys. The raw token is returned for delivery in the authentication cookie and must be treated as a secret. The registry has no database persistence or cross-process coordination. Application restart invalidates existing tokens and workspaces. FastAPI owns one authentication manager per lifespan, stops its cleanup loop before closing it, and then shuts down the equity executor.

See the [REST API contract](../../api/rest.md#users) for login, identity and logout responses, and [Workspaces and equity jobs](workspace-and-jobs.md) for locking and workspace lifecycle rules.

## Rate limiting

[`RateLimiter`](../../../src/plorangelab/services/rate_limiter.py) implements a transport-independent, in-memory token bucket keyed by string. The caller supplies a positive integer capacity, a finite positive refill rate in tokens per second, and optionally a monotonic clock and finite positive cleanup interval (default 60 seconds).

Each new key starts with a full bucket. `TokenBucket` stores fractional tokens and the last update time. At each `try_acquire(key)` call, the limiter calculates `min(capacity, tokens + elapsed * refill_rate)` using elapsed monotonic time and updates the timestamp. If at least one token is available, it consumes one and returns `(True, 0.0)`. Otherwise it consumes no token and returns `(False, (1 - tokens) / refill_rate)`. Refill is lazy; there is no periodic token-refill task. The returned delay assumes no further consumption by competing callers.

`remove_full_buckets()` deletes entries that would be fully replenished at the current time. A subsequent request for a removed key starts with a full bucket, preserving its admission behavior. `cleanup_loop()` sleeps for the configured interval, performs this cleanup, and repeats until cancelled.

Each limiter is intended for access from a single asyncio event loop. It does not synchronize across threads or processes, persist its state across restarts, or bound its total number of distinct keys. FastAPI owns the three instances and starts and cancels their cleanup tasks during the application lifespan. See [authentication rate limiting](../api/README.md#authentication-rate-limiting) for the actual policies, request keys, and HTTP error translation. The limiter does not itself execute password operations or limit concurrent hashing jobs.

## Bounded password processing

[`PasswordExecutor`](../../../src/plorangelab/services/password_executor.py) owns a dedicated `ThreadPoolExecutor` for synchronous password jobs. FastAPI creates one instance per lifespan and shares it between registration and login.

| Parameter | Default | Meaning |
| --- | ---: | --- |
| `max_workers` | 2 | Maximum concurrent worker threads executing jobs. |
| `max_pending` | 12 | Maximum outstanding jobs, including running and queued operations. |

`max_workers` must be at least one and `max_pending` must be at least `max_workers`. These defaults are defined in code, not environment settings. The worker limit does not cap threads created internally by the hashing library.

### Submission and accounting

1. `submit()` rejects a closed executor with `RuntimeError` and a full executor with `PasswordExecutorFullError`. It reserves a slot before submitting the callable with its arguments through `loop.run_in_executor()`. A submission failure restores the slot and propagates.
2. The returned `asyncio.Future` represents the worker result. If it is already done, completion accounting runs immediately; otherwise `add_done_callback()` schedules accounting on the owning event loop.
3. `await asyncio.shield(future)` awaits the result without propagating caller cancellation into the underlying future. A cancelled caller still receives `CancelledError`, but its running or queued job remains admitted until completion or cancellation by executor shutdown.
4. `_on_done()` retrieves any exception from a non-cancelled future, including failures of abandoned jobs, and releases the slot. Worker results and exceptions still reach callers that continue awaiting them.

Admission and accounting execute on a single asyncio event loop, without thread locks; worker code runs outside that loop. Capacity is released by completion accounting, which can run after the underlying job finishes. This prevents cancellation of a request from freeing a slot while work is still outstanding. The executor does not support cross-thread or cross-process access to its admission state.

### Shutdown and limits

`shutdown()` marks the executor closed, then offloads `ThreadPoolExecutor.shutdown(wait=True, cancel_futures=True)` to avoid blocking the event loop. Queued jobs are cancelled when possible, while running jobs finish. Successful shutdown waits for worker termination, not explicitly for every scheduled completion callback; the instance is not reused afterward.

These are process-local limits on request-path password jobs, not on database requests, overall application load, or the total native threads and memory used by Argon2. The dummy hash is generated separately at module import. Benchmark password cost, worker count, and admission capacity against deployment resources before public deployment. Rate limiting remains a separate per-key admission mechanism.

## Subsystem documents

- **[Range management](range-management.md):** Six player slots, street transitions, filter-tree semantics, weighted coverage, and clone–modify–publish updates.
- **[Workspaces and equity jobs](workspace-and-jobs.md):** Workspace expiration and deletion, worker submission, job states, progress/subscribers, cancellation, and synchronization boundaries.

## Domain algorithms used by services

- [Encoding](../encoding.md) — Parsing and storing weighted PLO ranges and board card representations.
- [Filter-expression engine](../filter-engine.md) — Parsing, compiling, and evaluating individual hand predicates, plus board-dependent definition generation.
- [Equity engine](../equity.md) — Exact and Monte Carlo equity calculations and stopping diagnostics.
- [Hand ranking](../hand-ranking.md) — Ranking-table generation and five-card ranking lookup.

## What belongs outside this folder?

Service documentation explains **state ownership and orchestration**, not the internals of domain algorithms or transport contracts. Document API routes, HTTP request/response formats, and SSE messages with their respective API components; keep the equity evaluator, encoder, and filter expression implementation details in the domain documents linked above.
