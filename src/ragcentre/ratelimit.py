"""A sliding-window event limiter shared by the audit log and the public routes."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any


class RateWindow:
    """At most ``limit`` events per key in any ``window`` seconds (a sliding window, so a burst across a
    minute boundary cannot double the cap)."""

    def __init__(self, window: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.window = window
        self.clock = clock
        self._lock = threading.Lock()
        self._events: dict[tuple[Any, ...], deque[float]] = {}
        self.dropped = 0

    def allow(self, key: tuple[Any, ...], limit: int) -> bool:
        now = self.clock()
        with self._lock:
            if len(self._events) > 4096:
                self._events = {k: v for k, v in self._events.items() if v and now - v[-1] < self.window}
            events = self._events.setdefault(key, deque())
            while events and now - events[0] >= self.window:
                events.popleft()
            if len(events) >= limit:
                self.dropped += 1
                return False
            events.append(now)
            return True
