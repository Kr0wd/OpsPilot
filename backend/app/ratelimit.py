"""Per-key sliding-window rate limiter. In process and in memory: it bounds one API process (a restart resets it,
and several replicas would each allow the full budget), which is enough for the single-process, simulator-only
deployment and is stated as a limitation in the README."""

import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable, Hashable


class RateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic, window_s: float = 60.0) -> None:
        self._clock, self._window = clock, window_s
        self._hits: dict[Hashable, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: Hashable, limit: int) -> float:
        """Record one request. Returns 0.0 if allowed, else the seconds until the oldest hit leaves the window.
        Rejected requests are not recorded, so a client that backs off recovers on schedule."""
        now = self._clock()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] >= self._window:
                q.popleft()
            if len(q) >= limit:
                return max(q[0] + self._window - now, 0.001)
            q.append(now)
            return 0.0
