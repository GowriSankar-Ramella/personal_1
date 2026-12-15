"""Things that happen around EVERY request.

Order (outermost first):
  1. observe   - one observability run per request: run id, timing, status.
  2. guard     - request size limit, rate limit, v1 deprecation headers.
Authentication is a dependency on the API routers (see routes.py).
"""
import threading
import time

from fastapi import FastAPI, Request

from assistant.api.errors import error_response
from assistant.observability import obs

# v1 is still served, but callers are told it is going away (see docs/M3-design.md).
V1_SUNSET = "Wed, 30 Sep 2027 00:00:00 GMT"


class RateLimiter:
    """Token bucket: up to `per_minute` requests, refilled continuously.

    Single user, so one bucket per client address (in practice: this machine).
    """

    def __init__(self):
        self._buckets: dict[str, tuple[float, float]] = {}   # key -> (tokens left, last time)
        self._lock = threading.Lock()

    def check(self, key: str, per_minute: int) -> float | None:
        """None if allowed; otherwise seconds to wait before trying again."""
        now = time.monotonic()
        rate = per_minute / 60.0
        with self._lock:
            tokens, last = self._buckets.get(key, (float(per_minute), now))
            tokens = min(float(per_minute), tokens + (now - last) * rate)
            if tokens < 1:
                self._buckets[key] = (tokens, now)
                return (1 - tokens) / rate
            self._buckets[key] = (tokens - 1, now)
            return None


def install_middleware(app: FastAPI, get_settings, limiter: RateLimiter) -> None:
    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/"):
            settings = get_settings()                     # live: limits can be tightened without restart
            if request.method in ("POST", "PUT", "PATCH"):
                length = request.headers.get("content-length")
                if length is None:
                    return error_response(411, "length_required", "send a Content-Length header")
                if not length.isdigit():
                    return error_response(400, "bad_request", "Content-Length must be a number")
                if int(length) > settings.max_request_bytes:
                    return error_response(413, "request_too_large",
                                          f"request body is larger than {settings.max_request_bytes} bytes")
            client = request.client.host if request.client else "local"
            wait = limiter.check(client, settings.rate_limit_per_minute)
            if wait is not None:
                seconds = max(1, int(wait + 0.999))
                return error_response(429, "rate_limited", f"too many requests; try again in {seconds}s",
                                      headers={"Retry-After": str(seconds)})
        response = await call_next(request)
        if path.startswith("/api/v1/"):
            response.headers["Deprecation"] = "true"
            response.headers["Sunset"] = V1_SUNSET
            response.headers["Link"] = '</api/v2/>; rel="successor-version"'
        return response

    @app.middleware("http")                               # added last = runs first (outermost)
    async def observe(request: Request, call_next):
        # Only the path is recorded: query strings can hold search words or file names.
        with obs.run(f"http.{request.method}", path=request.url.path) as run:
            start = time.perf_counter()
            response = await call_next(request)
            obs.record("http.request", status="ok" if response.status_code < 500 else "error",
                       duration_ms=round((time.perf_counter() - start) * 1000, 2),
                       details={"method": request.method, "path": request.url.path,
                                "status_code": response.status_code})
            response.headers["X-Run-Id"] = run.run_id
            return response
