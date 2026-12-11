"""A trading window per root (plan §107): outside it an order that adds
exposure, and an amend, are refused; a close of a named position is not.
NOW_MS is a Tuesday, 19:13 in São Paulo."""

from decimal import Decimal

from mt5_bridge.core.position_limits import parse_position_limits
from mt5_bridge.mt5.fake_client import FakeMt5Client

from testkit.app_builder import NOW_MS, build_test_app
from testkit.clock import FixedClock
from testkit.fixtures import WINZ25
from testkit.http_client import TypedTestClient

CLOSED = parse_position_limits('{"WIN": {"max_position": 5, "window": "09:05-17:45"}}')
OPEN = parse_position_limits('{"WIN": {"max_position": 5, "window": "09:00-20:00"}}')
# From 19:13:20 to 20:00:00, when OPEN closes.
TO_CLOSE = 46 * 60 + 40
OUTSIDE = "outside the trading window of WIN: 09:05-17:45 Monday to Friday, it is Tue 19:13 -03"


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


def test_an_order_outside_the_window_is_refused() -> None:
    app, fake, _state = build_test_app(position_limits=CLOSED)
    quote(fake)
    with TypedTestClient(app) as http:
        refused = http.post("/v1/orders", json=order("o-1")).json()

    assert (refused["state"], refused["reason"]) == ("REJECTED", OUTSIDE)
    assert fake.positions() == ()


def test_an_order_inside_the_window_passes() -> None:
    app, fake, _state = build_test_app(position_limits=OPEN)
    quote(fake)
    with TypedTestClient(app) as http:
        filled = http.post("/v1/orders", json=order("o-1")).json()

    assert filled["state"] == "FILLED"


def test_a_close_of_a_named_position_passes_outside_the_window() -> None:
    clock = FixedClock(NOW_MS)
    app, fake, _state = build_test_app(position_limits=OPEN, clock=clock)
    quote(fake)
    with TypedTestClient(app) as http:
        http.post("/v1/orders", json=order("o-1"))
        (position,) = fake.positions()
        clock.advance(TO_CLOSE)
        quote(fake)
        opening = http.post("/v1/orders", json=order("o-2")).json()
        close = http.post(
            "/v1/orders", json=order("c-1", side="SELL", position_ticket=position.ticket)
        ).json()

    assert opening["reason"].startswith("outside the trading window of WIN: 09:00-20:00")
    assert close["state"] == "FILLED"


def test_an_amend_outside_the_window_is_refused() -> None:
    clock = FixedClock(NOW_MS)
    app, _fake, _state = build_test_app(position_limits=OPEN, clock=clock)
    with TypedTestClient(app) as http:
        http.post("/v1/orders", json=order("l-1", type="LIMIT", price="90"))
        clock.advance(TO_CLOSE)
        refused = http.patch("/v1/orders/l-1", json={"price": "91"})

    assert refused.status_code == 409
    assert refused.json()["code"] == "AmendRefused"
    assert "it is Tue 20:00 -03" in refused.json()["detail"]
