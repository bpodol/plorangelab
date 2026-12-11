# Equity HTTP and SSE protocol

## Overview

Equity calculations are asynchronous **workspace jobs**. The client uses HTTP to submit or cancel a calculation and **Server-Sent Events (SSE)** to receive status, progress snapshots, and the terminal outcome. There is no WebSocket endpoint or `start` / `resume` / `cancel` JSON command protocol.

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `POST` | `/api/workspaces/{workspace_id}/equity` | Submit a new calculation. |
| `GET` | `/api/workspaces/{workspace_id}/equity/{job_id}/events` | Receive snapshots over SSE. |
| `POST` | `/api/workspaces/{workspace_id}/equity/{job_id}/cancel` | Request cooperative cancellation. |

Create the workspace and configure its ranges, board, and PLO mode through the [REST API](rest.md) before submitting a job. The engine uses the mode stored in the workspace; the equity submit request does **not** include a mode field.

The implementation lives in `src/plorangelab/api/routers/equity_sse.py` and the shared `EquityJob` service. See [backend API architecture](../backend/api/README.md) for locks, worker scheduling, and the notification bridge.

Both POST endpoints require an allowed `Origin` header under the application-wide [request origin policy](rest.md#request-origin-policy). The GET event stream bypasses this check. All three endpoints also require a valid `session_token` cookie and resolve the workspace within that authentication session. The origin check alone does not establish identity or ownership.

## Submit a calculation

```http
POST /api/workspaces/{workspace_id}/equity
Content-Type: application/json
```

```json
{"target_moe": 0.0015}
```

Accepted submission returns **HTTP 202**:

```json
{
  "status": "starting",
  "job_id": "example-job-id"
}
```

`starting` acknowledges job submission, **not** that the worker is already running. The job may initially be `pending` in the shared executor queue. At least two player slots must have ranges on the active street; only one unfinished calculation is permitted per workspace. A conflicting submission is rejected rather than silently replacing the running job.

The job belongs to the **workspace**, not to any SSE connection. Its latest progress snapshot and future are held in memory. An application restart loses this state.

## Stream events

```http
GET /api/workspaces/{workspace_id}/equity/{job_id}/events
Accept: text/event-stream
```

Successful authorized subscriptions return **HTTP 200** and `Content-Type: text/event-stream`. The server sends default (unnamed) SSE messages, so browser clients can use `EventSource.onmessage`:

```text
data: {"job_id":"example-job-id","status":"running","error":null,"details":{"equities":{"0":0.62,"2":0.38},"method":"monte-carlo","margins_of_error":{"0":0.002,"2":0.002},"simulations":50000,"attempts":52000,"stop_reason":null,"sampler":"rejection","effective_samples":null}}

```

Each message ends with a **blank line**. `event.data` is a JSON string and must be parsed. A job with no new progress may produce an SSE comment heartbeat instead:

```text
: heartbeat

```

Heartbeats keep the stream active but are not delivered to `onmessage`.

### Event payload

Every application message has this outer shape:

```json
{
  "job_id": "example-job-id",
  "status": "running",
  "error": null,
  "details": null
}
```

| Field | Type | Meaning |
| --- | --- | --- |
| `job_id` | string | Identifies the submitted workspace job. |
| `status` | `pending` \| `running` \| `completed` \| `cancelled` \| `failed` | Current job status. |
| `error` | string or null | Error detail when the job fails. |
| `details` | object or null | Equity snapshot or terminal result, when available. |

When `details` is present, its fields are:

| Field | Type | Meaning |
| --- | --- | --- |
| `equities` | object mapping player ID to number | Equity per original zero-based player slot. |
| `method` | `exact` \| `monte-carlo` | Calculation method. |
| `margins_of_error` | object mapping player ID to number/null, or null | Per-player precision, when applicable. |
| `simulations` | integer or null | Number of completed Monte Carlo simulations. |
| `attempts` | integer or null | Sampling attempts. |
| `stop_reason` | `target_reached` \| `max_simulations` \| `cancelled` \| `attempt_limit` \| null | Why computation stopped, if available. |
| `sampler` | `rejection` \| `importance` \| null | Sampler selected for Monte Carlo. |
| `effective_samples` | number or null | Effective sample count, if applicable. |

The player IDs appear as **string keys in JSON objects** (for example, `"0"` and `"2"`), not as positions in a dense array. `details` can be `null` while the job is pending or before the first progress report. Fields that do not apply to exact calculation can also be null.

### Status and completion

| Status | Interpretation | Terminal? |
| --- | --- | --- |
| `pending` | Accepted but not yet executing. | No |
| `running` | Worker executing; may include the latest partial estimate. | No |
| `completed` | Worker returned normally; inspect `details.stop_reason` for stopping criteria. | Yes |
| `cancelled` | Worker ended due to cancellation (possibly returning partial details). | Yes |
| `failed` | Worker raised an error; inspect `error`. | Yes |

A terminal status is sent once and the **server ends that stream**. Browser `EventSource` clients should also call `.close()` on a terminal event, otherwise the browser can attempt to reconnect to the ended stream.

The stream publishes the **latest known snapshot** rather than maintaining a queue of every progress update. An exact calculation may finish without intermediate Monte Carlo progress. Do not assume every intermediate sample count is delivered.

## Request cancellation

```http
POST /api/workspaces/{workspace_id}/equity/{job_id}/cancel
```

An accepted cancellation request returns **HTTP 202**:

```json
{
  "status": "cancelling",
  "job_id": "example-job-id"
}
```

Cancellation is **cooperative**: the endpoint signals a `threading.Event`, but does not interrupt a running thread or wait for it to finish. The client should keep reading SSE until a terminal event arrives. A worker may finish normally around the same time the cancellation request is accepted.

The active-job guard also applies to workspace mutations. Immediately submitting again after a cancellation acknowledgment may receive HTTP **409** until the prior job's future has finished.

## Disconnects, reconnection, and subscribers

- A transient network interruption puts native `EventSource` into its reconnection state. The browser retries the same GET stream without a custom WebSocket retry loop.
- The backend's `EquityJob` stores **one current subscriber**, not a broadcast fan-out. A newly subscribing stream replaces the earlier subscriber.
- On subscription, the stream inspects current job status/progress. It may skip intermediate progress that occurred while disconnected, and a terminal result can be returned from the stored job.
- Closing or losing an SSE stream does **not** inherently cancel the computation; Explicit job cancellation uses the separate HTTP request; owner revocation also requests cancellation.
- The current React hook deliberately treats an unrecoverable `EventSource.CLOSED` state or malformed message as a failure: it closes the stream, **requests cancellation**, releases the local job reference, and offers a fresh calculation rather than showing a manual Reconnect button.
- HTTP **202** confirms only that cancellation was requested. A quick new submission can be rejected while the old job is still ending.

The server does not provide a durable event log or cross-process resume mechanism. `EventSource` reconnection does not mean every past update is replayed.

## Failure and validation boundaries

- Missing, revoked, or expired authentication cookies normally return HTTP 401 before a stream is opened. An unknown, closed, expired, or foreign workspace returns HTTP 404; a job ID must identify that workspace's current job.
- An established stream checks revocation and the fixed expiry deadline before yielding new application events and exits when it observes either condition. Revocation wakes a waiting stream; the wait timeout is bounded by the remaining authentication lifetime. The server closes the stream without a special authentication SSE event. A response already started cannot change its HTTP status to 401, and data already yielded cannot be recalled.
- Logout requests cancellation of unfinished jobs in the revoked login's workspaces. Authentication expiry itself ends the stream; actual workspace cleanup/cancellation is triggered by an authentication lookup or the periodic sweep. Ordinary client disconnection alone does not cancel the job.
- A reconnect must authenticate again. If authentication has expired or been revoked, clients should stop reconnecting and restore authentication before creating a new workspace. The current frontend does not yet implement that flow.
- Submitting or cancelling with a missing or untrusted origin is rejected with HTTP **403** before the job handler executes.
- Submitting while a job is unfinished is rejected with HTTP **409**.
- Invalid request data (including bad target values) is rejected through FastAPI/Pydantic or domain validation.
- An HTTP error **before** a stream is established is distinct from a `failed` job event **inside** an established stream.
- The frontend parses `event.data` using JSON; its TypeScript interfaces do **not** provide runtime schema validation for all fields.

For specific request validation errors and other workspace endpoints, see the [REST API](rest.md). For the subscriber notification and worker lifecycle, see [Workspaces and equity jobs](../backend/services/workspace-and-jobs.md).

## Related documentation

- [REST API](rest.md)
- [Backend API architecture](../backend/api/README.md)
- [Workspaces and equity jobs](../backend/services/workspace-and-jobs.md)
- [Frontend state and data flow](../frontend/state-and-data-flow.md)
- [Equity engine](../backend/equity.md)
