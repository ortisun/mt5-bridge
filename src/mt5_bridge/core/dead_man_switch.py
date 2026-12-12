"""Lease-based dead-man switch (plan §107, §114).

Every heartbeat (re)establishes the lease. The switch does not act on expiry
itself; the caller (the worker loop) checks ``is_expired`` and drives
``core.emergency_actions.cancel_all_open_orders``.

A client that ends its work normally releases the lease, so that its silence
afterwards is not read as a death (a released lease never expires).

The lease is persisted (``DeadManLeaseStore``): a restart of the bridge does
not forget it, so a client that died while the bridge was down still has its
orders canceled at the first sweep after boot.
"""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

from mt5_bridge.core.database import BridgeDatabase


class LeaseRelease(StrEnum):
    """What a release found."""

    RELEASED = "RELEASED"
    """A live lease existed and is gone: silence no longer cancels anything."""
    NONE = "NONE"
    """No lease existed; nothing changed."""
    EXPIRED = "EXPIRED"
    """The lease had already expired. It is kept, so the sweep still cancels
    the open orders as for any expiry."""


def lease_audit_outcome(release: LeaseRelease) -> str:
    """The audit outcome of a release; prefixed, because an order state is
    also named EXPIRED."""
    return f"LEASE_{release.value}"


class LeaseStore(Protocol):
    def load(self) -> int | None: ...

    def save(self, expires_at_ms: int | None) -> None: ...


class DeadManLeaseStore:
    """The lease deadline in the bridge database: one row, epoch ms or NULL."""

    def __init__(self, db: BridgeDatabase) -> None:
        self._db = db

    def load(self) -> int | None:
        row = self._db.fetchone("SELECT expires_at_ms FROM dead_man_lease WHERE id = 1")
        return None if row is None or row["expires_at_ms"] is None else int(row["expires_at_ms"])

    def save(self, expires_at_ms: int | None) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO dead_man_lease (id, expires_at_ms, updated_at) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET expires_at_ms = excluded.expires_at_ms, "
                "updated_at = excluded.updated_at",
                (expires_at_ms, datetime.now(UTC).isoformat()),
            )


class DeadManSwitch:
    def __init__(self, *, timeout_seconds: float, store: LeaseStore | None = None) -> None:
        self._timeout_ms = round(timeout_seconds * 1000)
        self._store = store
        self._expires_at_ms: int | None = None if store is None else store.load()

    @property
    def expires_at_ms(self) -> int | None:
        """The lease deadline, epoch ms; ``None`` with no lease."""
        return self._expires_at_ms

    def _set(self, expires_at_ms: int | None) -> None:
        if self._store is not None:
            self._store.save(expires_at_ms)
        self._expires_at_ms = expires_at_ms

    @property
    def armed(self) -> bool:
        """Whether a lease is established."""
        return self._expires_at_ms is not None

    def heartbeat(self, *, now_ms: int) -> None:
        """(Re)establish the lease: it now expires one timeout after ``now_ms``."""
        self._set(now_ms + self._timeout_ms)

    def is_expired(self, now_ms: int) -> bool:
        """True only once a lease existed and its deadline has passed.

        A switch that never received a heartbeat is not "expired": there is
        no baseline silence to measure against yet.
        """
        return self._expires_at_ms is not None and self._expires_at_ms <= now_ms

    def release(self, *, now_ms: int) -> LeaseRelease:
        """End a live lease on the client's request.

        An expired lease is not released: the client was already silent past
        the timeout, and the sweep that acts on it must still run.
        """
        if self._expires_at_ms is None:
            return LeaseRelease.NONE
        if self._expires_at_ms <= now_ms:
            return LeaseRelease.EXPIRED
        self._set(None)
        return LeaseRelease.RELEASED

    def disarm(self) -> None:
        """Consume an expiry that has been acted on.

        The switch fires once per lease: after CANCEL_ALL it stays silent until
        the next heartbeat, so a rearm of the kill switch holds and the
        terminal is not re-cancelled on every sweep.
        """
        self._set(None)
