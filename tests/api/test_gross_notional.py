"""max_open_notional over orders and positions together (plan §107): a
filled order leaves the journal's working orders, but its position still
counts at its current price."""

from decimal import Decimal

from mt5_bridge.core.limits_guard import LimitsConfig
from mt5_bridge.mt5.fake_client import FakeMt5Client

from testkit.app_builder import build_test_app
from testkit.fixtures import WINZ25
from testkit.http_client import TypedTestClient

# A point of WIN is worth 0.20: one contract at 100 to 105 is 20 to 21.


def capped(notional: int) -> LimitsConfig:
    return LimitsConfig(
        symbol_allowlist=None,
        max_volume_per_order=Decimal(100),
        max_orders_per_minute=1000,
        max_open_notional=Decimal(notional),
        max_daily_loss=Decimal(10_000_000),
    )


def order(client_order_id: str, side: str = "BUY", **fields: object) -> dict[str, object]:
    return {
        "client_order_id": client_order_id,
        "symbol": WINZ25,
        "side": side,
        "type": "MARKET",
        "volume": "1",
        "time_in_force": "DAY",
        **fields,
    }


def quote(fake: FakeMt5Client) -> None:
    fake.set_tick(WINZ25, bid=Decimal(100), ask=Decimal(105), last=Decimal(100), volume=Decimal(1))


def test_held_positions_count_toward_the_notional() -> None:
    app, fake, _state = build_test_app(limits_config=capped(50))
    quote(fake)
    with TypedTestClient(app) as http:
        first = http.post("/v1/orders", json=order("o-1")).json()
        second = http.post("/v1/orders", json=order("o-2")).json()
        third = http.post("/v1/orders", json=order("o-3")).json()

    assert (first["state"], second["state"]) == ("FILLED", "FILLED")
    assert third["state"] == "REJECTED"
    assert third["reason"].startswith("order would exceed max_open_notional: 0 in orders, ")
    assert sum(p.volume for p in fake.positions()) == 2


def test_a_close_of_a_held_position_passes_over_the_cap() -> None:
    app, fake, _state = build_test_app(limits_config=capped(22))
    quote(fake)
    with TypedTestClient(app) as http:
        http.post("/v1/orders", json=order("o-1"))
        (position,) = fake.positions()
        refused = http.post("/v1/orders", json=order("o-2")).json()
        close = http.post(
            "/v1/orders", json=order("c-1", side="SELL", position_ticket=position.ticket)
        ).json()

    assert refused["state"] == "REJECTED"
    assert close["state"] == "FILLED"


def test_an_amend_counts_the_positions_held() -> None:
    app, fake, _state = build_test_app(limits_config=capped(40))
    quote(fake)
    with TypedTestClient(app) as http:
        http.post("/v1/orders", json=order("l-1", type="LIMIT", price="90"))
        http.post("/v1/orders", json=order("o-1"))
        refused = http.patch("/v1/orders/l-1", json={"price": "99"})

    assert refused.status_code == 409
    assert "max_open_notional" in refused.json()["detail"]


def test_an_order_that_only_reduces_the_net_position_passes_over_the_cap() -> None:
    """Plan §107: an order that only reduces exposure is never blocked by the
    notional, named or not, MARKET or resting."""
    app, fake, _state = build_test_app(limits_config=capped(30))
    quote(fake)
    with TypedTestClient(app) as http:
        http.post("/v1/orders", json=order("o-1"))
        (position,) = fake.positions()
        take_profit = http.post(
            "/v1/orders",
            json=order(
                "tp-1", side="SELL", type="LIMIT", price="120", position_ticket=position.ticket
            ),
        ).json()
        http.delete("/v1/orders/tp-1")
        unnamed = http.post("/v1/orders", json=order("c-1", side="SELL")).json()

    assert take_profit["state"] == "ACKNOWLEDGED"
    assert unnamed["state"] == "FILLED"


def test_a_reversal_counts_only_the_volume_beyond_the_position() -> None:
    """Long 1 at 100 (20.00), then SELL 3: the first contract closes it, two
    go beyond (40.00); 60.00 in all, under a cap of 61. Counting the whole
    order beside the position would make it 80.00."""
    app, fake, _state = build_test_app(limits_config=capped(61))
    quote(fake)
    with TypedTestClient(app) as http:
        http.post("/v1/orders", json=order("o-1"))
        reversal = http.post("/v1/orders", json=order("r-1", side="SELL", volume="3")).json()

    assert reversal["state"] == "FILLED"
