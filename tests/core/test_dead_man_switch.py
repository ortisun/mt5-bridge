"""DeadManSwitch: every heartbeat (re)establishes the lease."""

from mt5_bridge.core.database import BridgeDatabase
from mt5_bridge.core.dead_man_switch import DeadManLeaseStore, DeadManSwitch, LeaseRelease

TIMEOUT_S = 30


def test_fresh_switch_is_not_expired_before_any_heartbeat() -> None:
    switch = DeadManSwitch(timeout_seconds=TIMEOUT_S)

    assert switch.is_expired(now_ms=0) is False
    assert switch.armed is False


def test_a_heartbeat_arms_the_lease() -> None:
    switch = DeadManSwitch(timeout_seconds=TIMEOUT_S)

    switch.heartbeat(now_ms=0)

    assert switch.armed is True
    assert switch.is_expired(now_ms=0) is False


def test_lease_expires_after_the_timeout_without_renewal() -> None:
    switch = DeadManSwitch(timeout_seconds=TIMEOUT_S)
    switch.heartbeat(now_ms=0)

    assert switch.is_expired(now_ms=29_999) is False
    assert switch.is_expired(now_ms=30_000) is True


def test_renewal_before_expiry_extends_the_deadline() -> None:
    switch = DeadManSwitch(timeout_seconds=TIMEOUT_S)
    switch.heartbeat(now_ms=0)

    switch.heartbeat(now_ms=20_000)

    assert switch.is_expired(now_ms=30_000) is False
    assert switch.is_expired(now_ms=50_000) is True


def test_a_heartbeat_after_expiry_establishes_a_new_lease() -> None:
    switch = DeadManSwitch(timeout_seconds=TIMEOUT_S)
    switch.heartbeat(now_ms=0)

    switch.heartbeat(now_ms=30_000)

    assert switch.is_expired(now_ms=30_000) is False
    assert switch.is_expired(now_ms=60_000) is True


def test_disarm_consumes_the_lease_until_the_next_heartbeat() -> None:
    switch = DeadManSwitch(timeout_seconds=TIMEOUT_S)
    switch.heartbeat(now_ms=0)

    switch.disarm()

    assert switch.armed is False
    assert switch.is_expired(now_ms=30_000) is False


def test_release_ends_a_live_lease_so_silence_no_longer_expires_it() -> None:
    switch = DeadManSwitch(timeout_seconds=TIMEOUT_S)
    switch.heartbeat(now_ms=0)

    outcome = switch.release(now_ms=10_000)

    assert outcome is LeaseRelease.RELEASED
    assert switch.armed is False
    assert switch.is_expired(now_ms=1_000_000) is False


def test_release_without_a_lease_changes_nothing() -> None:
    switch = DeadManSwitch(timeout_seconds=TIMEOUT_S)

    assert switch.release(now_ms=0) is LeaseRelease.NONE
    assert switch.armed is False


def test_release_after_expiry_keeps_the_expiry_for_the_sweep() -> None:
    """A client that was silent past the timeout cannot erase that silence:
    the sweep still acts on the expired lease."""
    switch = DeadManSwitch(timeout_seconds=TIMEOUT_S)
    switch.heartbeat(now_ms=0)

    outcome = switch.release(now_ms=30_000)

    assert outcome is LeaseRelease.EXPIRED
    assert switch.is_expired(now_ms=30_000) is True


def test_a_heartbeat_after_a_release_arms_a_new_lease() -> None:
    switch = DeadManSwitch(timeout_seconds=TIMEOUT_S)
    switch.heartbeat(now_ms=0)
    switch.release(now_ms=1_000)

    switch.heartbeat(now_ms=2_000)

    assert switch.is_expired(now_ms=32_000) is True


class TestPersistedLease:
    """The lease outlives a restart of the bridge (plan §107)."""

    def test_a_lease_comes_back_after_a_restart_and_still_expires(self) -> None:
        db = BridgeDatabase(":memory:")
        DeadManSwitch(timeout_seconds=TIMEOUT_S, store=DeadManLeaseStore(db)).heartbeat(
            now_ms=1_000
        )

        restarted = DeadManSwitch(timeout_seconds=TIMEOUT_S, store=DeadManLeaseStore(db))

        assert restarted.armed
        assert restarted.is_expired(1_000 + TIMEOUT_S * 1000)

    def test_a_released_or_disarmed_lease_stays_gone(self) -> None:
        db = BridgeDatabase(":memory:")
        switch = DeadManSwitch(timeout_seconds=TIMEOUT_S, store=DeadManLeaseStore(db))
        switch.heartbeat(now_ms=1_000)
        switch.release(now_ms=1_001)
        released = DeadManSwitch(timeout_seconds=TIMEOUT_S, store=DeadManLeaseStore(db)).armed
        switch.heartbeat(now_ms=2_000)
        switch.disarm()
        disarmed = DeadManSwitch(timeout_seconds=TIMEOUT_S, store=DeadManLeaseStore(db)).armed

        assert (released, disarmed) == (False, False)

    def test_a_new_database_has_no_lease(self) -> None:
        switch = DeadManSwitch(
            timeout_seconds=TIMEOUT_S, store=DeadManLeaseStore(BridgeDatabase(":memory:"))
        )

        assert switch.armed is False
