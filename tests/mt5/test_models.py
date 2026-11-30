"""Value types: secrets never leak into a default ``repr()``, and the value of a point."""

from dataclasses import replace
from decimal import Decimal

from mt5_bridge.mt5.models import Mt5Credentials

from testkit.fixtures import dated_future_symbol, equity_symbol


def test_credentials_repr_never_includes_the_password() -> None:
    creds = Mt5Credentials(login=1, password="super-secret", server="Demo")

    text = repr(creds)

    assert "super-secret" not in text
    assert "login=1" in text
    assert "server='Demo'" in text


def test_the_value_of_a_point_is_the_tick_value_over_the_tick_size() -> None:
    """As the Rico demo terminal reported on 2026-11-29: 1.00 / 5 = 0.20 for the
    mini index, 0.01 / 0.01 = 1 for a share; no tick reported, no value."""
    assert dated_future_symbol().point_value == Decimal("0.2")
    assert equity_symbol().point_value == Decimal(1)
    assert replace(dated_future_symbol(), tick_value=Decimal(0)).point_value is None
