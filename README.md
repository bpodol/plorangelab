# PLO RangeLab

[![CI](https://github.com/bpodol/plorangelab/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/bpodol/plorangelab/actions/workflows/ci.yml)

**A poker range analysis and equity calculation application for Pot-Limit Omaha (PLO4 and PLO5).**

PLO RangeLab is a full-stack application built around a custom Python equity engine. It supports weighted hand ranges, multiway equity calculations, and range filtering.

**Status:** Under active development. The equity engine, backend services, REST API, equity calculation UI, filter-management UI, database infrastructure, and backend user registration and authentication are implemented, including origin-based CSRF protection, authentication rate limiting, and bounded password processing. Authentication-owned analysis workspaces and their lifecycle management are implemented. The frontend user API client is implemented. Authentication state management and UI workflows, saved range persistence, and further UI improvements remain pending.

## Features

- **PLO4 and PLO5** support for two to six players, with a shared game mode per workspace.
- **Weighted hand ranges** with card-blocker handling.
- **Exact equity calculations** and adaptive Monte Carlo simulations.
- **Preflop, flop, turn, and river** calculations.
- **Interactive range filtering** with nested filter groups, individual activation controls, weighted coverage statistics, and filter management through the frontend.
- **Board-dependent filter generation** for newly created flop, turn, and river states.
- **HTTP + Server-Sent Events (SSE)** for equity-job submission, streamed progress/results, and cancellation.
- **Authenticated workspace REST API** for managing player ranges and boards, returning current-street filter snapshots when ranges are added or replaced.
- **Workspace isolation** with multiple independent workspaces per authentication session, inactivity expiration, and cleanup on logout or authentication expiration.
- **User registration** with lowercase username normalization, Argon2id password hashing, and duplicate-username detection.
- **Backend authentication** with login, logout, current-user lookup, secure session cookies, and expiring in-memory authentication sessions.
- **Origin-based CSRF protection** for unsafe HTTP requests using a configured allowlist.
- **Authentication rate limiting** with per-IP registration limits and per-IP and normalized-username login limits.
- **Bounded password processing** with a dedicated thread pool and immediate overload rejection.

## Tech Stack

**Backend:** Python, FastAPI, NumPy, Numba, Pydantic, argon2-cffi, SSE.

**Database:** PostgreSQL, SQLAlchemy (async), Psycopg, Alembic.

**Frontend:** React, TypeScript, Vite.

**Infrastructure:** Docker, Docker Compose, GitHub Actions.

**Testing & Tools:** pytest, pytest-asyncio, Testcontainers, Vitest, Ruff, Oxlint, Prettier, uv, Git.

## Architecture

The application separates its components into:

- **Equity Engine:** Numba-compiled hand evaluation, exact enumeration, and Monte Carlo simulation.
- **Services:** User registration and authentication, workspace management, shared street states, automatic filter initialization, player-specific range filtering, and equity job execution.
- **API:** FastAPI HTTP endpoints for job submission/cancellation and SSE for equity updates, alongside REST routes for user registration, authentication, and workspace/range/filter management.
- **Database Infrastructure:** PostgreSQL schema, asynchronous SQLAlchemy engine and session factories, and Alembic-managed migrations.
- **Frontend:** React interface for interacting with the backend.

Equity calculations and password operations execute in separate dedicated worker pools to avoid blocking the API. Registration and login share a password executor with two workers and at most twelve outstanding operations per process.

FastAPI initializes the asynchronous database engine and session factory at startup. Registration persists accounts to PostgreSQL, and login retrieves them for password verification; connections are opened lazily when needed. Authentication sessions are held in a process-local registry with a fixed 24-hour lifetime. Each authentication session owns a separate `WorkspaceManager`, which manages independent analysis workspaces. Player ranges, filter states, and equity jobs remain in memory and are not persisted across application restarts.

All workspace endpoints require authentication and resolve workspaces only within the current authentication session, including when the same user has multiple logins. Revocation invalidates owned workspaces before asynchronous cleanup requests cooperative cancellation of unfinished equity jobs. SSE streams stop on authentication revocation or expiration; expired authentication sessions are cleaned up on access or during periodic cleanup. Workspace inactivity expiration is checked on lookup and does not expire workspaces with unfinished equity jobs.

Authentication and workspace authorization are implemented in the backend API. The frontend provides typed API clients for registration, login, current-user lookup, and logout, but does not yet integrate these operations into application workflows. Do not expose this intermediate implementation publicly until resource limits and appropriate deployment safeguards are in place.

## Documentation

Technical documentation is organized by subsystem:

- [Backend Architecture](docs/backend/README.md) — Backend components,
  responsibilities, and execution flows.
- [Authentication Sessions](docs/backend/services/README.md#authentication-sessions) — Token storage, expiration, revocation, and lifecycle.
- [Authentication Rate Limiting](docs/backend/api/README.md#authentication-rate-limiting) — Admission policy, limits, and HTTP rejection behavior.
- [Bounded Password Processing](docs/backend/services/README.md#bounded-password-processing) — Admission limits, cancellation, and shutdown.
- [Database Infrastructure](docs/backend/database.md) — Database schema, asynchronous connectivity, migrations, development setup, and integration testing.
- [Frontend Architecture](docs/frontend/README.md) — React application
  structure, component responsibilities, and workflows.
- [Frontend State and Data Flow](docs/frontend/state-and-data-flow.md) —
  State ownership, HTTP job requests, and SSE lifecycle.
- [REST API](docs/api/rest.md) — Endpoints, request and response schemas,
  and error handling.
- [Equity SSE Protocol](docs/api/sse.md) — Equity job submission,
  streamed status/progress/results, cancellation, and reconnection.


## Getting Started

### Requirements

- Python and [uv](https://docs.astral.sh/uv/)
- [Node.js 24 LTS](https://nodejs.org/) and npm
- [Docker](https://docs.docker.com/get-docker/) with Docker Compose support (required for local PostgreSQL and database integration tests).

### Backend

From the repository root, install dependencies:

```bash
uv sync
```

Configure the database before running the backend locally. Create a `.env` file in the repository root using `.env.example` as a template and configure the database credentials, `DATABASE_URL`, and `ALLOWED_ORIGINS`.

Start PostgreSQL:

```bash
docker compose up -d
```

Apply database migrations:

```bash
uv run --env-file .env alembic upgrade head
```

Start the FastAPI development server:

```bash
uv run --env-file .env uvicorn plorangelab.api.main:app --reload
```

`DATABASE_URL` and `ALLOWED_ORIGINS` are required at startup. `ALLOWED_ORIGINS` is a comma-separated list of trusted client origins (for example, `http://localhost:5173` for a Vite development server running at that address). Match the actual browser-facing scheme, host, and port, without a trailing slash or path. Unsafe HTTP requests without an allowed `Origin` receive HTTP 403, including requests from non-browser clients. See the [REST API origin policy](docs/api/rest.md#request-origin-policy).

Engine initialization does not check database connectivity; registration and login require a reachable, migrated PostgreSQL database. If the environment is already configured, `--env-file .env` is unnecessary.

For authentication testing, use HTTPS (or the HTTPS TestClient setup used by the API tests) because the session cookie has the `Secure` attribute. The HTTP development command above does not configure TLS. See the [REST API authentication contract](docs/api/rest.md#users) for cookie behavior.

For detailed configuration, migration commands, and storage behavior, see [Database Infrastructure](docs/backend/database.md).

### Frontend

In a separate terminal, from the repository root:

```bash
cd frontend
npm ci
npm run dev
```

Open the local URL printed by Vite.

**Current limitation:** Workspace creation and analysis requests require a valid authentication cookie. Although the frontend user API client is implemented, authentication state management and UI workflows are not yet available. Starting both development servers alone does not enable an end-to-end analysis workflow. Use the backend API or automated tests to exercise authenticated workspaces until frontend authentication workflows are integrated.


## Tests and Code Quality

### Backend

Run the complete backend test suite:

```bash
uv run pytest
```

Database integration tests require a running Docker daemon. Testcontainers automatically provisions a disposable PostgreSQL instance, applies Alembic migrations, and removes the container after the test session.

Run database integration tests separately:

```bash
uv run pytest tests/integration/
```

No manually configured test database or test environment file is required.

Run linting:

```bash
uv run ruff check .
```

Check formatting:

```bash
uv run ruff format --check .
```

### Frontend

From the `frontend/` directory:

Run the frontend tests:

```bash
npm test
```

Run linting:

```bash
npm run lint
```

Check formatting:

```bash
npm run format:check
```

Run the TypeScript compilation and production build:

```bash
npm run build
```

## Roadmap

- Integrate registration, login, logout, and authentication state into the frontend.
- Implement range serialization and saved range persistence.
- Add straight draw automatic filter generation.
- Finalize the MVP interface.
- Add workspace and authentication-session resource limits, targeted performance benchmarks, and deployment documentation.

---
