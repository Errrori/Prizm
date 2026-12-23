"""轻量滑窗限流器（进程内），用于注册/重置入口的 IP 限流。"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable


class SlidingWindowLimiter:
    def __init__(
        self,
        max_events: int,
        window_seconds: float,
        *,
        now: Callable[[], float] | None = None,
    ) -> None:
        if max_events <= 0:
            raise ValueError("max_events 必须大于 0")
        if window_seconds <= 0:
            raise ValueError("window_seconds 必须大于 0")
        self._max_events = max_events
        self._window_seconds = window_seconds
        self._now = now or time.monotonic
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        current = self._now()
        cutoff = current - self._window_seconds
        with self._lock:
            bucket = self._events.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self._max_events:
                return False
            bucket.append(current)
            return True

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


__all__ = ["SlidingWindowLimiter"]
