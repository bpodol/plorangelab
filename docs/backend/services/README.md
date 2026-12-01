# Backend services

## Start here

The services layer connects the application's **in-memory session lifecycle**, **player-range state**, **filtering**, **equity computation**, **user registration and authentication**, and **rate limiting**. It delegates domain algorithms to the encoder, filter-expression engine, and equity engine.

This page is a **navigation map**: use it to find which component owns a behavior, then follow the subsystem document or source file for details.

## Service map

```text
SessionManager (session_manager.py)
`-- Session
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
|-- security/passwords.py (password hashing)
`-- db/repositories/users.py (user insertion)
    `-- PostgreSQL

login() (users.py)
|-- db/repositories/users.py (user lookup)
|-- security/passwords.py (password verification)
`-- AuthSessionManager (auth_session_manager.py)
    `-- in-memory authentication sessions

RateLimiter (rate_limiter.py)
`-- per-key TokenBucket state
```

Each session owns a `RangeManager`. The session may also reference a job created with `start_equity_job()`. The application caller attaches and coordinates that job; it is **not automatically registered by the job factory**.

The `ThreadPoolExecutor` used for equity jobs is supplied by the caller and is not owned by the service layer.

## Find the right component

| Investigating… | Start with | Source |
| --- | --- | --- |
| User registration, username normalization, duplicate detection | [User registration](#user-registration) | [`users.py`](../../../src/plorangelab/services/users.py) |
| Credential verification and login | [User login](#user-login) | [`users.py`](../../../src/plorangelab/services/users.py) |
| Authentication token issuance, expiry, revocation | [Authentication sessions](#authentication-sessions) | [`auth_session_manager.py`](../../../src/plorangelab/services/auth_session_manager.py) |
| Token bucket admission and cleanup | [Rate limiting](#rate-limiting) | [`rate_limiter.py`](../../../src/plorangelab/services/rate_limiter.py) |
| Session creation, inactivity, deletion, cleanup | [Sessions and equity jobs](session-and-jobs.md) | [`session_manager.py`](../../../src/plorangelab/services/session_manager.py) |
| Job submission, status, cancellation, progress notifications | [Sessions and equity jobs](session-and-jobs.md) | [`equity_job.py`](../../../src/plorangelab/services/equity_job.py) |
| Adding/removing players, changing the shared board, invoking equity | [Range management](range-management.md) | [`range_manager.py`](../../../src/plorangelab/services/range_manager.py) |
| Flop/turn/river state reuse, range carryover, board blockers | [Range management](range-management.md) | [`range_manager.py`](../../../src/plorangelab/services/range_manager.py) |
| Generated filter installation, filter groups, activation, weighted coverage, selected ranges | [Range management](range-management.md) | [`player_range.py`](../../../src/plorangelab/services/player_range.py) |

## Follow a calculation through the code

A useful investigation path is:

1. **Find the session.** `SessionManager` returns a session with its own `RangeManager`.
2. **Prepare ranges.** `RangeManager` manages the shared PLO mode, all existing street states, and six player slots per street. Each occupied slot holds a `PlayerRange` responsible for that street's current filtered range. New postflop street states install automatically generated filter definitions without activating them.
3. **Start work.** The caller invokes `start_equity_job()` with a `RangeManager` and an existing executor. The worker calls `RangeManager.calculate_equity()`.
4. **Compute.** `calculate_equity()` gathers occupied players' current ranges and calls the equity engine.
5. **Report results.** `EquityJob` retains the latest progress snapshot and notifies one subscriber; its `Future` holds the final result or exception.
6. **Clean up.** `SessionManager` can expire a session on lookup or delete it explicitly, requesting cancellation for an unfinished associated job.

The sequence describes the **service-level flow**. Session-job association, API routing, SSE delivery, and executor creation are responsibilities of code outside the two job/session service modules.

## User registration

`services/users.py` coordinates account creation independently of HTTP. The caller supplies a validated username, plaintext password, and an `AsyncSession` without an active transaction.

1. Hash the password using `await asyncio.to_thread(hash_password, password)` before opening the session transaction. This uses the event loop's default executor, not the dedicated two-worker equity executor.
2. Convert the username to lowercase, enter `async with session.begin()`, and call the user repository's `create_user()` with the encoded hash. The repository adds and flushes the ORM object.
3. Exit the transaction context, committing on success, and return the persisted `User`. If an exception occurs inside the context, the transaction is rolled back.
4. Outside the transaction context, translate a SQLAlchemy `IntegrityError` only when its original Psycopg exception is `UniqueViolation` for `uq_users_username`. Raise `UsernameAlreadyExistsError` with the original exception as its cause. Other failures propagate.

PostgreSQL enforces username uniqueness. Lowercase storage makes registrations through this service case-insensitive; direct database or repository writes are not normalized. The API translates the business exception into HTTP 409.

[`security/passwords.py`](../../../src/plorangelab/security/passwords.py) uses a shared `argon2-cffi` `PasswordHasher` with its default Argon2id parameters. `hash_password()` generates a fresh random salt and returns the entire encoded hash, including algorithm parameters and salt. `verify_password()` returns `True` for a match and `False` for `VerifyMismatchError`; malformed hashes and unexpected verification failures propagate. Passwords are not stripped or case-normalized.

Registration does not authenticate a user, create an authentication session, or associate analysis sessions with an account.

See [Database infrastructure](../database.md#request-scoped-sessions-and-transaction-ownership) for transaction ownership and [REST API](../../api/rest.md#register-user) for the HTTP contract.

## User login

`login()` in `services/users.py` authenticates credentials and returns a new opaque authentication token. Like registration, it expects an `AsyncSession` without an active transaction. The configured session factory uses `expire_on_commit=False`, allowing the service to read the loaded user attributes after the lookup transaction ends.

1. Normalize the username to lowercase and retrieve the user through `get_user_by_username()` inside `async with session.begin()`.
2. After the transaction has ended, select the stored password hash if the user exists, or `DUMMY_PASSWORD_HASH` otherwise. The dummy hash is generated once at module import with the same hasher.
3. Verify the original password using `await asyncio.to_thread(verify_password, password, password_hash)`. No database transaction is held during password verification. Performing a hash verification for unknown usernames reduces credential-lookup timing differences; it does not guarantee identical response times.
4. Raise `InvalidCredentialsError` if the user is missing or verification returns `False`, even when the submitted password matches the dummy hash. Unexpected database or verification errors propagate.
5. Only after successful verification of an existing account, call `AuthSessionManager.create_session(user.id)` and return the raw token. The router owns cookie creation and translates invalid credentials into HTTP 401.

Both hashing and verification use the event loop's default executor, not the dedicated equity executor. An application-specific password admission/concurrency limit and deployment-time hashing benchmarks remain pending before public deployment.

Origin-based CSRF protection is enforced by the [API middleware](../api/README.md#csrf-protection), and authentication rate limiting by [API dependencies](../api/README.md#authentication-rate-limiting), not the user service.

## Authentication sessions

`AuthSessionManager` owns a separate process-local registry for authenticated user identity. It is distinct from `SessionManager`, which owns analysis state, and from SQLAlchemy database sessions.

```text
AuthSessionManager
`-- _sessions: dict[bytes, AuthSession]
    |-- key: SHA-256 digest of bearer token
    `-- AuthSession (frozen dataclass)
        |-- user_id: UUID
        |-- created_at: UTC datetime
        `-- expires_at: UTC datetime
```

| Operation | Contract |
| --- | --- |
| `create_session(user_id)` | Generate a token with `secrets.token_urlsafe(32)`, store its SHA-256 digest and session metadata, and return the raw token. |
| `get_user_id(token)` | Look up its digest; return the user UUID, or `None` if unknown or expired. Remove expired entries encountered during lookup. |
| `revoke_session(token)` | Remove the matching digest if present; unknown tokens are ignored. |
| `remove_expired_sessions()` | Remove every entry with `expires_at <= now`. |
| `cleanup_loop()` | Sleep for `CLEANUP_INTERVAL` (3,600 seconds), remove expired entries, and repeat until cancelled. |

The fixed lifetime (`SESSION_TTL`) is 24 hours from creation, measured using UTC wall-clock timestamps. Lookups do not refresh it. An expired token is rejected immediately on lookup even if periodic cleanup has not run yet. Multiple sessions may belong to one user; revoking one does not revoke the others.

Only token digests are retained as registry keys. The raw token is returned to the caller for delivery in the authentication cookie and must be treated as a secret. The registry is intended for use from one asyncio event loop; it has no thread synchronization, database persistence, or cross-process coordination. Application restart invalidates existing tokens. FastAPI creates one manager per lifespan, starts its cleanup task, and cancels and awaits that task at shutdown.

The manager resolves identity from session metadata; it does not re-query the account, associate analysis sessions with users, or enforce resource ownership. See the [REST API contract](../../api/rest.md#users) for login, identity and logout responses.

## Rate limiting

[`RateLimiter`](../../../src/plorangelab/services/rate_limiter.py) implements a transport-independent, in-memory token bucket keyed by string. The caller supplies a positive integer capacity, a finite positive refill rate in tokens per second, and optionally a monotonic clock and finite positive cleanup interval (default 60 seconds).

Each new key starts with a full bucket. `TokenBucket` stores fractional tokens and the last update time. At each `try_acquire(key)` call, the limiter calculates `min(capacity, tokens + elapsed * refill_rate)` using elapsed monotonic time and updates the timestamp. If at least one token is available, it consumes one and returns `(True, 0.0)`. Otherwise it consumes no token and returns `(False, (1 - tokens) / refill_rate)`. Refill is lazy; there is no periodic token-refill task. The returned delay assumes no further consumption by competing callers.

`remove_full_buckets()` deletes entries that would be fully replenished at the current time. A subsequent request for a removed key starts with a full bucket, preserving its admission behavior. `cleanup_loop()` sleeps for the configured interval, performs this cleanup, and repeats until cancelled.

Each limiter is intended for access from a single asyncio event loop. It does not synchronize across threads or processes, persist its state across restarts, or bound its total number of distinct keys. FastAPI owns the three instances and starts and cancels their cleanup tasks during the application lifespan. See [authentication rate limiting](../api/README.md#authentication-rate-limiting) for the actual policies, request keys, and HTTP error translation. The limiter does not itself execute password operations or limit concurrent hashing jobs.

## Subsystem documents

- **[Range management](range-management.md):** Six player slots, street transitions, filter-tree semantics, weighted coverage, and clone–modify–publish updates.
- **[Sessions and equity jobs](session-and-jobs.md):** Session expiration and deletion, worker submission, job states, progress/subscribers, cancellation, and synchronization boundaries.

## Domain algorithms used by services

- [Encoding](../encoding.md) — Parsing and storing weighted PLO ranges and board card representations.
- [Filter-expression engine](../filter-engine.md) — Parsing, compiling, and evaluating individual hand predicates, plus board-dependent definition generation.
- [Equity engine](../equity.md) — Exact and Monte Carlo equity calculations and stopping diagnostics.
- [Hand ranking](../hand-ranking.md) — Ranking-table generation and five-card ranking lookup.

## What belongs outside this folder?

Service documentation explains **state ownership and orchestration**, not the internals of domain algorithms or transport contracts. Document API routes, HTTP request/response formats, and SSE messages with their respective API components; keep the equity evaluator, encoder, and filter expression implementation details in the domain documents linked above.
