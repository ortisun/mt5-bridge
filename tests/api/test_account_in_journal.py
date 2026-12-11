"""Each order is journaled with the active login, and the order rate
restarts with an account switch (plan §114)."""

from decimal import Decimal

from mt5_bridge.core.limits_guard import LimitsConfig
from mt5_bridge.mt5.fake_client import FakeMt5Client
from mt5_bridge.mt5.models import Mt5Credentials

from testkit.app_builder import build_test_app
from testkit.fixtures import WINZ25
from testkit.http_client import TypedTestClient

TWO_A_MINUTE = LimitsConfig(
    symbol_allowlist=None,
    max_volume_per_order=Decimal(100),
    max_orders_per_minute=2,
    max_open_notional=Decimal(10_000_000),
    max_daily_loss=Decimal(10_000_000),
)


def order(client_order_id: str) -> dict[str, object]:
    return {
        "client_order_id": client_order_id,
        "symbol": WINZ25,
        "side": "BUY",
        "type": "MARKET",
        "volume": "1",
        "time_in_force": "DAY",
    }


def quote(fake: FakeMt5Client) -> None:
    fake.set_tick(WINZ25, bid=Decimal(100), ask=Decimal(105), last=Decimal(100), volume=Decimal(1))


def test_an_order_is_journaled_with_the_active_login() -> None:
    app, fake, state = build_test_app()
    quote(fake)
    with TypedTestClient(app) as http:
        http.post("/v1/orders", json=order("o-1"))

    entry = state.journal.get_no_transaction("o-1")
    assert entry is not None
    assert entry.account == state.active_account.account_id


def test_the_order_rate_restarts_with_another_account() -> None:
    app, fake, state = build_test_app(limits_config=TWO_A_MINUTE)
    quote(fake)
    with TypedTestClient(app) as http:
        http.post("/v1/orders", json=order("o-1"))
        http.post("/v1/orders", json=order("o-2"))
        capped = http.post("/v1/orders", json=order("o-3")).json()
        state.active_account.bind(
            alias="other",
            credentials=Mt5Credentials(login=99_999_999, password="x", server="Other-Demo"),
        )
        after_switch = http.post("/v1/orders", json=order("o-4")).json()

    assert capped["reason"] == "max_orders_per_minute already reached"
    assert after_switch["state"] == "FILLED"
    entry = state.journal.get_no_transaction("o-4")
    assert entry is not None and entry.account == "99999999"
