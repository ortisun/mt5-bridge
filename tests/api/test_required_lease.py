"""MT5_BRIDGE_REQUIRE_LEASE: an order that adds exposure needs a live
dead-man lease; a close of a named position does not."""

from decimal import Decimal

from mt5_bridge.mt5.fake_client import FakeMt5Client

from testkit.app_builder import NOW_MS, build_test_app
from testkit.clock import FixedClock
from testkit.fixtures import WINZ25
from testkit.http_client import TypedTestClient

NO_LEASE = "no live dead-man lease: send a heartbeat first (MT5_BRIDGE_REQUIRE_LEASE)"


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


def test_an_order_without_a_lease_is_refused_and_one_with_it_fills() -> None:
    app, fake, _state = build_test_app(require_lease=True)
    quote(fake)
    with TypedTestClient(app) as http:
        before = http.post("/v1/orders", json=order("o-1")).json()
        http.post("/v1/heartbeat")
        after = http.post("/v1/orders", json=order("o-2")).json()

    assert (before["state"], before["reason"]) == ("REJECTED", NO_LEASE)
    assert after["state"] == "FILLED"


def test_an_expired_lease_does_not_count() -> None:
    clock = FixedClock(NOW_MS)
    app, fake, _state = build_test_app(require_lease=True, clock=clock, dead_man_timeout_seconds=30)
    quote(fake)
    with TypedTestClient(app) as http:
        http.post("/v1/heartbeat")
        clock.advance(31)
        quote(fake)
        refused = http.post("/v1/orders", json=order("o-1")).json()

    assert refused["reason"] == NO_LEASE


def test_a_close_of_a_named_position_needs_no_lease() -> None:
    app, fake, state = build_test_app(require_lease=True)
    quote(fake)
    with TypedTestClient(app) as http:
        http.post("/v1/heartbeat")
        http.post("/v1/orders", json=order("o-1"))
        http.delete("/v1/heartbeat")
        (position,) = fake.positions()
        close = http.post(
            "/v1/orders", json=order("c-1", side="SELL", position_ticket=position.ticket)
        ).json()

    assert close["state"] == "FILLED"
    assert state.dead_man_switch.armed is False


def test_an_amend_needs_a_lease() -> None:
    app, _fake, _state = build_test_app(require_lease=True)
    with TypedTestClient(app) as http:
        http.post("/v1/heartbeat")
        http.post("/v1/orders", json=order("l-1", type="LIMIT", price="90"))
        http.delete("/v1/heartbeat")
        refused = http.patch("/v1/orders/l-1", json={"price": "91"})

    assert (refused.status_code, refused.json()["code"]) == (409, "AmendRefused")


def test_without_the_setting_no_lease_is_needed() -> None:
    app, fake, _state = build_test_app()
    quote(fake)
    with TypedTestClient(app) as http:
        filled = http.post("/v1/orders", json=order("o-1")).json()

    assert filled["state"] == "FILLED"
