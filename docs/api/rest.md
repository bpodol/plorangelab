# REST API contract

## Overview

The REST API manages **user registration, authentication, analysis workspaces, community boards, player ranges, and filter trees**. Equity jobs are submitted and cancelled through HTTP endpoints; progress and results are delivered through [Server-Sent Events (SSE)](sse.md).

This document describes routes implemented by `src/plorangelab/api/routers/workspaces.py`, `players.py`, `filters.py`, `users.py`, and the equity HTTP routes in `equity_sse.py`, with schemas from `src/plorangelab/api/schemas.py`. It is a client-facing contract; see [backend API architecture](../backend/api/README.md) for synchronization and implementation details.

Paths below are relative to the API host. Bodies and responses use JSON except where no body is returned. `{session_id}` identifies an in-memory workspace and `{player_id}` is a **zero-based integer 0 through 5**.

## Request origin policy

The application enforces origin-based CSRF protection before route handling, including for requests that do not require authentication.

- `GET`, `HEAD`, and `OPTIONS` bypass origin validation.
- All other methods require an `Origin` header whose value exactly matches an entry in `ALLOWED_ORIGINS`.
- Missing or untrusted origins receive HTTP 403, before endpoint execution or request-body validation. `Referer` is not used as a fallback.

```json
{"detail": "Invalid request origin"}
```

Browser clients normally have the `Origin` header supplied by the browser for unsafe requests. Non-browser clients must explicitly provide an allowed origin. For example, when `http://localhost:5173` is configured:

```http
Origin: http://localhost:5173
```

The allowlist matches the client origin, not a URL path. This policy is not CORS configuration or authentication; supplying an allowed origin does not establish a user's identity. See [backend API architecture](../backend/api/README.md#csrf-protection) for configuration and limitations.

## Endpoint index

| Method | Path | Success | Purpose |
| --- | --- | --- | --- |
| `POST` | `/api/users` | 201 (empty) | Register a user. |
| `POST` | `/api/users/login` | 200 (empty) | Authenticate and issue a session cookie. |
| `GET` | `/api/users/me` | 200 | Return the authenticated user ID. |
| `POST` | `/api/users/logout` | 204 (empty) | Revoke the current authentication session and clear its cookie. |
| `POST` | `/api/sessions` | 201 | Create an empty workspace. |
| `POST` | `/api/sessions/{session_id}/equity` | 202 | Submit an equity calculation; returns a job ID. |
| `POST` | `/api/sessions/{session_id}/equity/{job_id}/cancel` | 202 | Request cooperative job cancellation. |
| `GET` | `/api/sessions/{session_id}/equity/{job_id}/events` | 200 (stream) | Subscribe to equity status, progress, and results via SSE. |
| `PUT` | `/api/sessions/{session_id}/mode` | 204 | Change the workspace-wide PLO mode. |
| `PUT` | `/api/sessions/{session_id}/board` | 200 | Set or clear the shared board. |
| `PUT` | `/api/sessions/{session_id}/players/{player_id}` | 200 | Create or replace a player's range. |
| `DELETE` | `/api/sessions/{session_id}/players/{player_id}` | 204 | Clear a player slot. |
| `POST` | `/api/sessions/{session_id}/players/{player_id}/filters` | 201 | Save a filter. |
| `POST` | `/api/sessions/{session_id}/players/{player_id}/groups` | 201 | Create a group. |
| `PATCH` | `/api/sessions/{session_id}/players/{player_id}/filters/{name}` | 200 | Activate/deactivate a filter or group node. |
| `PATCH` | `/api/sessions/{session_id}/players/{player_id}/groups/{name}` | 200 | Same activation operation. |
| `POST` | `/api/sessions/{session_id}/players/{player_id}/filters/clear` | 200 | Deactivate all filters without deleting them. |
| `DELETE` | `/api/sessions/{session_id}/players/{player_id}/filters/{name}` | 200 | Delete a filter or group subtree. |
| `DELETE` | `/api/sessions/{session_id}/players/{player_id}/groups/{name}` | 200 | Same deletion operation. |

The `/filters/{name}` and `/groups/{name}` aliases share handlers; the service identifies a node by **name and parent-group path**, not by the URL segment's asserted type. No workspace-list, workspace-detail, or workspace-delete REST route is present in the current routers.

## Users

### Authentication rate limits

Registration and login are subject to independent token buckets:

| Endpoint | Key | Burst capacity | Refill rate |
| --- | --- | ---: | --- |
| `POST /api/users` | Client IP | 3 | 1 token per 60 seconds |
| `POST /api/users/login` | Client IP | 10 | 1 token per 12 seconds |
| `POST /api/users/login` | Lowercase username | 5 | 1 token per 60 seconds |

Each admitted attempt consumes one token from each applicable bucket, including attempts that subsequently fail with invalid credentials or duplicate usernames. Login checks the IP bucket first and then the username bucket. A username rejection does not refund the IP token; an IP rejection does not consume or allocate a username bucket. The username limit is shared across client IPs and applies even to unknown accounts.

**429 response:** an applicable bucket has insufficient tokens. The endpoint does not execute and no new session cookie is issued. `Retry-After` contains the time in whole seconds, rounded up, until the rejecting bucket has enough tokens for one attempt, assuming no competing requests. A subsequent request can still be rejected by another bucket.

```http
HTTP/1.1 429 Too Many Requests
Retry-After: 60
Content-Type: application/json

{"detail": "Too many requests"}
```

**400 response:** client address information is unavailable (`{"detail": "Unable to identify client"}`).

Origin rejection occurs before rate limiting. Registration's IP dependency can run even for a request that fails field validation; login's rate-limit dependency requires a valid `LoginRequest`. Do not assume all invalid requests are free of rate-limit accounting. Identity lookup and logout are not subject to these limits. See [authentication rate limiting](../backend/api/README.md#authentication-rate-limiting) for policy details and limitations.

### Password-processing capacity

Registration and login share a process-local password executor, with two worker threads and at most twelve outstanding operations (running and queued combined). After applicable rate limits and request validation, a submission that cannot obtain a slot is rejected immediately rather than waiting for capacity. Login performs its database lookup before submitting verification.

**503 response:** password-processing capacity is exhausted. Registration does not create an account and login does not create an authentication session or issue a new cookie.

```json
{"detail": "Authentication service temporarily unavailable"}
```

Unlike HTTP 429, this response describes shared server capacity rather than a per-key request limit. No `Retry-After` header is supplied for this rejection. Previously consumed rate-limit tokens are not refunded. Identity lookup and logout do not submit password operations. See [bounded password processing](../backend/services/README.md#bounded-password-processing) for the executor lifecycle.

### Register user

`POST /api/users`

**Request** (`RegisterUserRequest`):

```json
{
  "username": "Poker_Player",
  "password": "example_password"
}
```

- `username`: required string, 3–32 characters; only ASCII letters, digits and underscores are accepted. The service stores the lowercase form, so `Poker_Player` and `poker_player` conflict.
- `password`: required string, 8–128 characters. Passwords are case-sensitive; Unicode and whitespace are allowed and the value is not stripped or otherwise modified. The backend stores a salted Argon2id hash, not the plaintext password.

**201 response:** empty body (not JSON). Registration creates an account but does not log the user in or create an authentication session.

**409 response:** the normalized username already exists.

```json
{"detail": "Username already exists"}
```

**422 response:** invalid or missing credentials, or malformed JSON. See [Error responses and validation](#error-responses-and-validation). Neither the submitted password nor its hash is part of the success or conflict response.

No authentication is required for this endpoint. HTTP 400 and 429 may also be returned by the [rate-limit dependency](#authentication-rate-limits), and HTTP 503 if [password-processing capacity](#password-processing-capacity) is exhausted.

### Login

`POST /api/users/login`

**Request** (`LoginRequest`): the same JSON fields as registration. The username has the same format and is looked up in lowercase. The password must contain 1–128 characters; unlike registration, login does not impose an eight-character minimum. The original password is verified without stripping whitespace or changing case.

**200 response:** empty body, with a `Set-Cookie` header for `session_token`.

| Cookie attribute | Value |
| --- | --- |
| `HttpOnly` | Enabled; browser JavaScript cannot read the cookie. |
| `Secure` | Enabled; use HTTPS for normal client integration. |
| `SameSite` | `lax` |
| `Max-Age` | `86400` seconds (24 hours). |
| `Path` | `/` |
| `Domain` | Not set (host-only cookie). |

The token is an opaque bearer credential, not a JWT. The browser stores and sends it according to cookie rules; it is not returned in the response body. Do not copy it into JavaScript-managed storage. Each successful login creates an independent authentication session.

**401 response:** unknown username or incorrect password, with the same response for either case and no new session cookie:

```json
{"detail": "Invalid username or password"}
```

**422 response:** invalid or missing request fields, or malformed JSON, using the same sanitized validation format as registration. HTTP 400 and 429 may also be returned by the [rate-limit dependencies](#authentication-rate-limits), and HTTP 503 if [password-processing capacity](#password-processing-capacity) is exhausted.

### Get current user

`GET /api/users/me`

No request body. Requires a valid `session_token` cookie.

**200 response** (`CurrentUserResponse`; illustrative UUID):

```json
{"user_id": "a1b2c3d4-1234-4567-89ab-0123456789ab"}
```

**401 responses:**

- Missing cookie: `{"detail": "Authentication required"}`.
- Unknown, expired, or revoked token: `{"detail": "Invalid or expired authentication session"}`.

The lookup does not query PostgreSQL or extend the authentication session lifetime.

### Logout

`POST /api/users/logout`

No request body. If a `session_token` cookie is present, the server revokes the matching authentication session, invalidates its workspaces, and requests cancellation of their unfinished equity jobs. Existing SSE streams observe revocation and close. Other logins, including those belonging to the same user, are unaffected.

**204 response:** empty body, with a `Set-Cookie` header instructing the browser to delete `session_token` (`Max-Age=0`, matching cookie path and security attributes). Logout also succeeds when the cookie is missing, expired, or unknown; repeated logout requests are safe. If workspace cleanup raises unexpectedly, the token is already invalidated but the request may fail before the cookie deletion response is sent.

### Authentication scope

Authentication sessions expire 24 hours after creation and are lost on application restart. `/api/users/me` and **all** `/api/sessions` routes (including equity submit, cancel, and the SSE GET) require a valid `session_token` cookie. Registration, login, and logout do not require an existing authenticated session. Unsafe methods still require an allowed origin.

Workspace ownership is scoped to the **authentication session**, not just the user account. Each login can create multiple workspaces. The same user's other logins cannot access them. A missing or invalid authentication cookie normally yields HTTP 401; a workspace ID not found in the current login's registry, including an ID owned by another login, yields HTTP 404. The server does not disclose whether that ID exists elsewhere.

Logout invalidates owned workspaces immediately; expiration is enforced on authentication lookup, with workspace invalidation and cleanup triggered by that lookup or the periodic sweep. Open SSE streams also check their own authentication deadline. Workspace and authentication-session count limits, proactive idle workspace cleanup, durable workspace storage, and cross-process coordination are not implemented. Do not expose the application publicly without appropriate resource limits and deployment safeguards.

See [Authentication sessions](../backend/services/README.md#authentication-sessions) for service-level lifetime and storage rules.

## Workspaces and board

### Create workspace

`POST /api/sessions`

No request body is defined. Creates a workspace with six empty player slots, a preflop street state, no community board, and PLO4 as the default workspace-wide mode.

**201 response** (`SessionResponse`; illustrative identifier):

```json
{
  "session_id": "example-session-id"
}
```

The existing `/api/sessions` URL, `{session_id}` path parameter and `session_id` JSON field in `SessionResponse` are retained for client compatibility; all identify workspaces, not authentication sessions. A workspace ID is required for subsequent requests. A successful workspace lookup refreshes its activity; inactivity expiration is checked on lookup, with a **30-minute** timeout when no unfinished equity job exists.

### Change PLO mode

`PUT /api/sessions/{session_id}/mode`

**Request** (`ModeRequest`):

```json
{ "mode": 5 }
```

`mode` is required and must be `4` or `5`.

The mode is shared by all players and streets within the workspace. A successful change determines how subsequently added ranges are encoded and how equity calculations are performed.

Changing to the currently selected mode is a no-op, even when player ranges exist.

Changing to a different mode is rejected if any player range exists in the workspace. The mode change does not clear the board or existing street states.

**204 response:** no response body.

**409 response:** a different mode was requested while player ranges exist in the workspace, or an unfinished equity calculation prevents mutation.

**422 response:** invalid mode value.

### Update or clear board

`PUT /api/sessions/{session_id}/board`

**Request** (`BoardRequest`):

```json
{ "board": "AsKd7h" }
```

`board` is **required** but may be `null` to clear the board:

```json
{ "board": null }
```

A non-null string must describe a valid flop (3 cards), turn (4 cards), or river (5 cards) in concatenated two-character card notation. Full card validation is performed by the underlying encoder/service, not the Pydantic field type.


**200 response** (`BoardResponse`; illustrative response after clearing the board to preflop):

```json
{
  "players": [
    {
      "base_hands": 1200,
      "filtered_hands": 1200,
      "filtered_coverage": 1.0,
      "filters": {}
    },
    null,
    null,
    null,
    null,
    null
  ]
}
```

`players` contains six current-street snapshots in player slot order. Empty slots contain `null`.

Each occupied slot includes:
- `base_hands`: Number of hands in the current street's base range.
- `filtered_hands`: Number of hands remaining after current-street filtering.
- `filtered_coverage`: Weighted coverage relative to the current street's base range.
- `filters`: Complete filter tree for the current street.

On a newly constructed flop, turn, or river state, the backend automatically generates a filter tree for each occupied player. Generated nodes are initially inactive, so generation alone does not reduce `filtered_hands`. The example above shows the preflop state, where automatic postflop filters do not apply.

Returning to a previously visited compatible street reuses its existing filter state without regeneration. Setting the board to `null` returns players to preflop and discards their postflop street states.

See [Range Management](../backend/services/range-management.md).


## Player ranges

### Create or replace a range

`PUT /api/sessions/{session_id}/players/{player_id}`

**Request** (`RangeRequest`):

```json
{ "hands": "50%" }
```

- `hands` is a required range-expression string. The encoder interprets supported percentage and explicit weighted-hand notation; see [encoding](../backend/encoding.md).
- The range is interpreted using the workspace's current PLO mode.
- `player_id` must be in **0 through 5**.

A new range replaces the selected player's range and filter configurations across all existing streets. The manager recreates that player's preflop range and propagates it through existing postflop boards, removing blocked hands. It generates automatic filters **only for the currently active street**, if that street has a board; inactive cached streets are not eagerly regenerated for the replaced player. Other player slots remain unchanged.

**200 response** (`PlayerFilterSnapshotResponse`; illustrative preflop example):

```json
{
  "base_hands": 2,
  "filtered_hands": 2,
  "filtered_coverage": 1.0,
  "filters": {}
}
```

The response has the same snapshot fields as board updates and filter mutations. On an active postflop board, `filters` contains the newly generated filter tree; its nodes are initially inactive. `base_hands` is the number of combinations after board blockers and any applicable parent-street range selection. `filtered_hands` and `filtered_coverage` describe the active street's effective selection.

### Remove a range

`DELETE /api/sessions/{session_id}/players/{player_id}`

**204 response:** no response body. Clears the selected player's slot across all existing street states while leaving the shared mode, boards, and other player slots unchanged. Removing an empty slot is allowed.

## Filters and groups

All filter routes operate on the **specified player's active street**. Saved filters represent evaluated membership selections; activation controls which of those selections currently affect that player's range.

### Shared mutation response

All successful filter and group mutations return a `PlayerFilterSnapshotResponse` containing the affected player's updated current-street state.

For example, creating an inactive root-level filter might return:

```json
{
  "base_hands": 4,
  "filtered_hands": 4,
  "filtered_coverage": 1.0,
  "filters": {
    "aces": {
      "type": "filter",
      "name": "aces",
      "expression": "AA",
      "coverage": 0.25,
      "active": false
    }
  }
}
```

Values are illustrative.

`filtered_coverage` represents the effective weighted coverage of the current street's base range. It is not necessarily relative to the original preflop range, because filtering from previous streets may already have narrowed the current street's base range.

Each filter or group's `coverage` describes its membership coverage independently of activation. Therefore, creating an inactive filter can leave `filtered_coverage` at `1.0`.

The response contains the complete resulting filter tree, not only the modified node.

### Addressing nested nodes

On **POST** creation requests, `path` is a JSON array of parent group names, starting at the root:

```json
{
  "expression": "As",
  "name": "ace_of_spades",
  "path": ["draws", "blockers"]
}
```

On **PATCH** and **DELETE** node routes, supply the same parent path as **repeated query parameters**:

```text
?path=draws&path=blockers
```

The target's `{name}` is **not** included in `path`. Omit `path` for a root-level node. Names should be URL-encoded when embedded in paths. Each name is unique within its parent group; separate groups may reuse the same child name.

### Create a filter

`POST /api/sessions/{session_id}/players/{player_id}/filters`

**Request** (`FilterCreateRequest`):

| Field | Type | Behavior |
| --- | --- | --- |
| `expression` | string | Required, nonempty; parsed by the filter engine. |
| `name` | string or null | Optional; defaults to the expression when omitted/null. |
| `path` | array of strings | Optional; defaults to the root (`[]`). |

**201 response** (`PlayerFilterSnapshotResponse`; illustrative):

```json
{
  "base_hands": 4,
  "filtered_hands": 4,
  "filtered_coverage": 1.0,
  "filters": {
    "aces": {
      "type": "filter",
      "name": "aces",
      "expression": "AA",
      "coverage": 0.25,
      "active": false
    }
  }
}
```

The new filter's `coverage` describes its weighted membership coverage relative to the current street's base range. The snapshot's `filtered_coverage` describes the player's effective range coverage.

A root-level filter is created inactive. A nonempty filter created directly inside an active group may start active. Zero-match filters may be saved but not directly activated.

### Create a group

`POST /api/sessions/{session_id}/players/{player_id}/groups`

**Request** (`GroupCreateRequest`):

```json
{ "name": "draws", "path": [] }
```

`name` is required and nonempty; `path` is an optional array of parent group names. New groups are always empty and inactive, even inside active groups.

**201 response** (`PlayerFilterSnapshotResponse`; illustrative):

```json
{
  "base_hands": 4,
  "filtered_hands": 4,
  "filtered_coverage": 1.0,
  "filters": {
    "draws": {
      "type": "group",
      "name": "draws",
      "coverage": 0.0,
      "active": false,
      "filters": {}
    }
  }
}
```

The response includes the newly created group in the complete filter tree. New groups are always empty and inactive, including groups created inside active parent groups.

### Activate or deactivate a node

Either route:

```text
PATCH /api/sessions/{session_id}/players/{player_id}/filters/{name}
PATCH /api/sessions/{session_id}/players/{player_id}/groups/{name}
```

Optional `?path=...` identifies parent groups.

**Request** (`SetActiveRequest`):

```json
{ "active": true }
```

Activating a leaf also activates its ancestor groups without activating siblings. Activating a group recursively activates descendants; deactivating a group recursively deactivates them. Activation of a node whose membership matches zero hands is rejected.

**200 response** (`PlayerFilterSnapshotResponse`; illustrative):

```json
{
  "base_hands": 4,
  "filtered_hands": 1,
  "filtered_coverage": 0.25,
  "filters": {
    "aces": {
      "type": "filter",
      "name": "aces",
      "expression": "AA",
      "coverage": 0.25,
      "active": true
    }
  }
}
```

The response reflects the resulting activation state, filtered hand count, and effective weighted coverage.

The snapshot's `filtered_coverage` may differ from the addressed node's membership `coverage`.

### Clear filters

`POST /api/sessions/{session_id}/players/{player_id}/filters/clear`

No request body is used. **Deactivates** all filters and groups for that street while retaining definitions and hierarchy. The range reverts to that street's base range.

**200 response** (`PlayerFilterSnapshotResponse`; illustrative):

```json
{
  "base_hands": 4,
  "filtered_hands": 4,
  "filtered_coverage": 1.0,
  "filters": {
    "aces": {
      "type": "filter",
      "name": "aces",
      "expression": "AA",
      "coverage": 0.25,
      "active": false
    }
  }
}
```

The effective range returns to the street's base range, so `filtered_hands` equals `base_hands` and `filtered_coverage` becomes `1.0`.

### Delete a node

Either route:

```text
DELETE /api/sessions/{session_id}/players/{player_id}/filters/{name}
DELETE /api/sessions/{session_id}/players/{player_id}/groups/{name}
```

An optional repeated `path` query identifies the parent group hierarchy. Deleting a group deletes all descendants.

**200 response** (`PlayerFilterSnapshotResponse`; illustrative):

```json
{
  "base_hands": 4,
  "filtered_hands": 4,
  "filtered_coverage": 1.0,
  "filters": {}
}
```

The response contains the complete updated filter tree with the deleted node removed. Deleting a group also removes its descendants.

The effective hand count and weighted coverage are recalculated based on the remaining active filters. In this example, deleting the only filter restores the unfiltered base range.



## Equity jobs (HTTP + SSE)

The equity API separates **submission**, **subscription**, and **cancellation**:

1. `POST /api/sessions/{session_id}/equity` with `{"target_moe": 0.0015}` accepts a job and returns HTTP **202** with a `job_id` and `"status": "starting"`.
2. `GET /api/sessions/{session_id}/equity/{job_id}/events` opens a `text/event-stream` response. Each `data:` line carries a JSON snapshot with `job_id`, `status`, `error`, and `details`. A blank line terminates each SSE event.
3. `POST /api/sessions/{session_id}/equity/{job_id}/cancel` requests cooperative cancellation. HTTP **202** returns `{"status": "cancelling", "job_id": "..."}`; the worker may continue until it observes the cancellation event.

No separate PLO mode is sent with an equity request: the calculation uses the workspace's `RangeManager` mode. An unfinished calculation prevents a second submission for the same workspace and blocks range/board/filter mutations.

For status values, result fields, terminal behavior, reconnection, heartbeats, and examples, see the [Equity SSE protocol](sse.md).

## Error responses and validation

| Status | When |
| --- | --- |
| **400** | Client address information is unavailable to an authentication rate-limit dependency. |
| **401** | Invalid login credentials, or missing, invalid, revoked, or expired authentication cookie on a protected endpoint. |
| **403** | Missing or untrusted request origin on a method other than GET, HEAD, or OPTIONS. |
| **404** | A workspace is unknown to the current login (including one owned by another login), expired, or closed; or the requested equity job is not current. |
| **409** | A mutation or second calculation is attempted while an equity calculation is unfinished, a different PLO mode is requested while player ranges exist, or the normalized username is already registered. |
| **422** | Invalid request field/path value or invalid domain operation, such as a bad board, range, filter expression, group path, or missing mutation target. |
| **429** | Registration or login rate limit exceeded; includes `Retry-After` in seconds. |
| **503** | Shared password-processing capacity exhausted during registration or login. |

The API has **two 422 response styles**:

- Request validation errors generated by FastAPI/Pydantic contain a structured list under `detail`. The application-wide handler includes only `type`, `loc`, and `msg` per error, omitting raw `input` and `ctx` fields. Error messages and locations must not embed sensitive data.
- Domain `ValueError` exceptions caught by routers produce a string under `detail`, for example `{"detail": "..."}`.

Missing filter or group nodes during mutations produce HTTP 422. The old filter-tree GET endpoints are no longer exposed; complete filter trees are returned through player-range PUT responses, board-change responses, and successful filter mutation responses. The code also does not provide an explicit HTTP `DELETE /api/sessions/{session_id}` route.

## Concurrency and workspace lifetime

Workspace REST mutations, including mode changes, run under `editable_workspace()`, which acquires the workspace lock, checks both the workspace and owner closure state, and rejects unfinished equity jobs with HTTP 409. Service-level range and filter updates prepare replacement state before publishing successful changes, but clone-based failure atomicity is not a substitute for synchronization.

Retrieving a workspace through an API dependency refreshes its activity. Workspaces expire on lookup when inactivity is strictly greater than **30 minutes** and no job is unfinished. There is no periodic workspace inactivity sweep. The owning authentication session's revocation or expiration cleanup also removes its registered workspaces and requests cooperative cancellation.

An operation already admitted before revocation may finish while cleanup waits for its lock. Workspace creation racing with manager closure can return HTTP 401; a stale workspace reference rejected by the guard returns HTTP 404. A successful cancellation acknowledgment does not mean the worker has stopped.

## Related documentation

- [Backend API architecture](../backend/api/README.md)
- [Equity SSE protocol](sse.md)
- [Range management](../backend/services/range-management.md)
- [Filter-expression engine](../backend/filter-engine.md)
- [Encoding](../backend/encoding.md)
