"""Progressive delay for repeated failed sign-ins.

A hard lockout lets anyone who knows a username keep its owner out, so there is none here. A client that
has failed more than a few times to sign in as one name, or to sign in as anyone, waits before its next
attempt is looked at, and the wait doubles with each further failure up to a cap. The wait applies to every
attempt from that client, the right password included, so guessing is slow while a correct password always
gets through once the wait is over. State is per (username, client address) and per client address, so
wrong guesses from one client change nothing for another.

State lives in this process and is bounded: entries older than the window are forgotten, and when there are
too many the oldest go first. A client that has to wait holds one request thread while it does, so the number
of waiting requests is bounded too; past it the request is refused at once with 429.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable

from ragcentre.errors import RateLimited


class LoginThrottle:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        free_per_name: int = 3,
        free_per_address: int = 10,
        base_delay: float = 1.0,
        max_delay: float = 5.0,
        window: float = 900.0,
        max_entries: int = 10_000,
        max_waiting: int = 16,
    ) -> None:
        self.clock = clock
        self.sleep = sleep
        self.free_per_name = free_per_name
        self.free_per_address = free_per_address
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.window = window
        self.max_entries = max_entries
        self.max_waiting = max_waiting
        self._lock = threading.Lock()
        # key -> (failures in the window, time of the last one); oldest first.
        self._failures: OrderedDict[tuple[str, ...], tuple[int, float]] = OrderedDict()
        self._waiting = 0

    def _count(self, key: tuple[str, ...], now: float) -> int:
        entry = self._failures.get(key)
        if entry is None or now - entry[1] > self.window:
            return 0
        return entry[0]

    def _delay(self, failures: int, free: int) -> float:
        if failures <= free:
            return 0.0
        return float(min(self.max_delay, self.base_delay * 2 ** (failures - free - 1)))

    def delay_for(self, username: str, address: str) -> float:
        """Seconds this client waits before an attempt as ``username`` is looked at."""
        now = self.clock()
        with self._lock:
            return max(
                self._delay(self._count(("name", username, address), now), self.free_per_name),
                self._delay(self._count(("address", address), now), self.free_per_address),
            )

    def wait(self, username: str, address: str) -> None:
        """Hold the attempt for its delay. ``RateLimited`` when too many attempts are already waiting."""
        delay = self.delay_for(username, address)
        if delay <= 0:
            return
        with self._lock:
            if self._waiting >= self.max_waiting:
                raise RateLimited("Too many sign-in attempts; try again shortly.")
            self._waiting += 1
        try:
            self.sleep(delay)
        finally:
            with self._lock:
                self._waiting -= 1

    def failed(self, username: str, address: str) -> None:
        now = self.clock()
        with self._lock:
            for key in (("name", username, address), ("address", address)):
                self._failures[key] = (self._count(key, now) + 1, now)
                self._failures.move_to_end(key)
            while len(self._failures) > self.max_entries:
                self._failures.popitem(last=False)

    def succeeded(self, username: str, address: str) -> None:
        """A correct password ends the failures for this name from this address (not the address's own count)."""
        with self._lock:
            self._failures.pop(("name", username, address), None)

    def reset(self) -> None:
        """Forget every failure (for tests that share one process-wide context)."""
        with self._lock:
            self._failures.clear()
