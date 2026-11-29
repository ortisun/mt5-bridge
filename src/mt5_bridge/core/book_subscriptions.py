"""Who still needs the depth of each symbol, so the terminal can be told to stop.

The terminal streams the depth of a symbol from ``market_book_add`` until
``market_book_release``; the first read through ``Mt5Client.order_book``
subscribes it. Without a release every symbol ever asked for stays
subscribed until the session ends, and the terminal keeps receiving its
depth from the broker.

Two kinds of reader keep a subscription alive:

- a stream connection subscribed to the ``book`` channel holds the symbol
  (``acquire``) until it unsubscribes or disconnects (``release``);
- a one-off read (``GET /v1/book/{symbol}``) only ``touch``-es it: the first
  snapshot after a fresh subscription is usually empty, so releasing right
  after the read would make every read empty. The subscription stays for
  ``idle_seconds`` after the last touch.

``due_releases`` names the symbols nobody holds and nobody read within the
idle window; the caller releases them on the worker thread
(``api.background.release_idle_books_once``). The registry itself never
calls the terminal.
"""

import threading
from collections import Counter
from datetime import datetime, timedelta

DEFAULT_IDLE_SECONDS = 60.0


class BookSubscriptions:
    """Thread-safe: stream connections and the background sweep share one."""

    def __init__(self, *, idle_seconds: float = DEFAULT_IDLE_SECONDS) -> None:
        if idle_seconds < 0:
            raise ValueError("idle_seconds must not be negative")
        self._idle = timedelta(seconds=idle_seconds)
        self._lock = threading.Lock()
        self._holders: Counter[str] = Counter()
        self._last_used: dict[str, datetime] = {}

    def acquire(self, symbol: str, *, now: datetime) -> None:
        """A stream starts needing ``symbol``."""
        with self._lock:
            self._holders[symbol] += 1
            self._last_used[symbol] = now

    def release(self, symbol: str, *, now: datetime) -> None:
        """A stream stops needing ``symbol``; the idle window starts now."""
        with self._lock:
            if self._holders[symbol] <= 1:
                del self._holders[symbol]
            else:
                self._holders[symbol] -= 1
            if symbol in self._last_used:
                self._last_used[symbol] = now

    def touch(self, symbol: str, *, now: datetime) -> None:
        """A one-off read used ``symbol``."""
        with self._lock:
            self._last_used[symbol] = now

    def due_releases(self, *, now: datetime) -> tuple[str, ...]:
        """The symbols to release now, sorted; each is forgotten as it is named."""
        with self._lock:
            due = sorted(
                symbol
                for symbol, used_at in self._last_used.items()
                if self._holders[symbol] == 0 and now - used_at >= self._idle
            )
            for symbol in due:
                del self._last_used[symbol]
                self._holders.pop(symbol, None)
            return tuple(due)

    def held(self) -> frozenset[str]:
        """The symbols at least one stream holds."""
        with self._lock:
            return frozenset(symbol for symbol, count in self._holders.items() if count > 0)


__all__ = ["DEFAULT_IDLE_SECONDS", "BookSubscriptions"]
