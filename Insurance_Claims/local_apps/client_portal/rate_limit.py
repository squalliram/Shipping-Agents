"""Small in-memory sliding-window limiter for the unauthenticated chat endpoints.

It protects LLM spend and disk usage for a single-process local deployment. Behind a
shared proxy or several workers, enforce limits at the gateway instead.
"""

import os
import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

WINDOW_SECONDS = 60


class RateLimiter:
    def __init__(self, env_var: str, default_per_minute: int):
        self.env_var = env_var
        self.default = default_per_minute
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()  # sync dependencies run concurrently in the threadpool

    def limit(self) -> int:
        """Requests per minute per client; 0 or a negative value disables the limiter."""
        try:
            return int(os.environ.get(self.env_var, self.default))
        except ValueError:
            return self.default

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()

    def __call__(self, request: Request) -> None:
        limit = self.limit()
        if limit <= 0:
            return
        now = time.monotonic()
        with self._lock:  # expiry, capacity check and append must be one atomic step
            hits = self._hits[request.client.host if request.client else "unknown"]
            while hits and now - hits[0] > WINDOW_SECONDS:
                hits.popleft()
            allowed = len(hits) < limit
            if allowed:
                hits.append(now)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="Too many requests; please wait a minute and try again.",
                headers={"Retry-After": str(WINDOW_SECONDS)},
            )


session_limiter = RateLimiter("CLIENT_SESSIONS_PER_MINUTE", 10)
message_limiter = RateLimiter("CLIENT_MESSAGES_PER_MINUTE", 30)
