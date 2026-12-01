"""Apply application-wide HTTP request origin validation."""

from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from fastapi.responses import JSONResponse

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


async def csrf_protection(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Reject unsafe requests whose Origin is not explicitly allowed.

    GET, HEAD, and OPTIONS bypass origin validation. All other methods
    require an exact match against the configured origin allowlist,
    regardless of authentication status. Missing or untrusted origins
    receive HTTP 403 before downstream request handling.

    This policy mitigates CSRF; it does not implement CORS or
    authenticate callers. Safe-method handlers must not perform
    security-sensitive state changes.
    """
    if request.method not in SAFE_METHODS:
        origin = request.headers.get("origin")

        if origin not in request.app.state.allowed_origins:
            return JSONResponse(
                status_code=403,
                content={"detail": "Invalid request origin"},
            )

    return await call_next(request)
