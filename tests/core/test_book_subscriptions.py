"""Who still needs a symbol's depth: streams hold it, one-off reads touch it."""

from datetime import UTC, datetime, timedelta

import pytest

from mt5_bridge.core.book_subscriptions import BookSubscriptions

T0 = datetime(2026, 11, 28, 13, 0, tzinfo=UTC)


def test_a_held_symbol_is_never_due() -> None:
    registry = BookSubscriptions(idle_seconds=60)
    registry.acquire("WINZ26", now=T0)

    assert registry.due_releases(now=T0 + timedelta(hours=1)) == ()
    assert registry.held() == {"WINZ26"}


def test_a_symbol_is_due_once_the_last_holder_left_for_the_idle_window() -> None:
    registry = BookSubscriptions(idle_seconds=60)
    registry.acquire("WINZ26", now=T0)
    registry.acquire("WINZ26", now=T0)
    registry.release("WINZ26", now=T0)
    registry.release("WINZ26", now=T0 + timedelta(seconds=10))

    assert registry.due_releases(now=T0 + timedelta(seconds=69)) == ()
    assert registry.due_releases(now=T0 + timedelta(seconds=70)) == ("WINZ26",)


def test_a_due_symbol_is_named_once() -> None:
    registry = BookSubscriptions(idle_seconds=0)
    registry.touch("PETR4", now=T0)

    assert registry.due_releases(now=T0) == ("PETR4",)
    assert registry.due_releases(now=T0) == ()


def test_a_read_restarts_the_idle_window() -> None:
    registry = BookSubscriptions(idle_seconds=60)
    registry.touch("PETR4", now=T0)
    registry.touch("PETR4", now=T0 + timedelta(seconds=50))

    assert registry.due_releases(now=T0 + timedelta(seconds=100)) == ()
    assert registry.due_releases(now=T0 + timedelta(seconds=110)) == ("PETR4",)


def test_releasing_more_than_was_acquired_does_not_hold_a_negative_count() -> None:
    registry = BookSubscriptions(idle_seconds=0)
    registry.acquire("WINZ26", now=T0)
    registry.release("WINZ26", now=T0)
    registry.release("WINZ26", now=T0)

    assert registry.held() == frozenset()
    assert registry.due_releases(now=T0) == ("WINZ26",)


def test_a_negative_idle_window_is_refused() -> None:
    with pytest.raises(ValueError, match="idle_seconds"):
        BookSubscriptions(idle_seconds=-1)
