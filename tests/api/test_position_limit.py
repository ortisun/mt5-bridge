"""The position limit per root through the running app (plan §107): orders
that would let a side of a root exceed ``max_position`` are journaled as
REJECTED with the reason, and nothing reaches the terminal."""

import asyncio
from decimal import Decimal

from mt5_bridge.api.background import sweep_dead_man_once
from mt5_bridge.core.position_limits import PositionLimits, RootLimit
from mt5_bridge.mt5.fake_client import FakeMt5Client
from mt5_bridge.mt5.models import (
    FillingMode,
    NewOrderIntent,
    OrderSide,
    OrderType,
    PositionAccounting,
    TimeInForce,
)

from testkit.app_builder import NOW_MS, build_test_app
from testkit.clock import FixedClock
from testkit.fixtures import PETR4, WINZ25
from testkit.http_client import TypedTestClient

WIN_TWO = PositionLimits({"WIN": RootLimit(max_position=Decimal(2))})


def order(
    client_order_id: str, side: str, volume: str = "1", **fields: object
) -> dict[str, object]:
    return {
        "client_order_id": client_order_id,
        "symbol": WINZ25,
        "side": side,
        "type": "MARKET",
        "volume": volume,
        "time_in_force": "DAY",
        **fields,
    }


def quote(fake: FakeMt5Client, symbol: str = WINZ25) -> None:
    fake.set_tick(symbol, bid=Decimal(100), ask=Decimal(105), last=Decimal(100), volume=Decimal(1))


def net_volume(fake: FakeMt5Client) -> Decimal:
    return sum(
        (p.volume if p.side.value == "BUY" else -p.volume for p in fake.positions()), Decimal(0)
    )


class TestNetting:
    def test_buys_stop_at_the_limit(self) -> None:
        """Probe P2 of the risk audit: thirty market buys of one all filled
        under an open-notional cap, because filled orders stop counting."""
        app, fake, _state = build_test_app(position_limits=WIN_TWO)
        quote(fake)
        with TypedTestClient(app) as http:
            states = [http.post("/v1/orders", json=order(f"o-{n}", "BUY")).json() for n in range(3)]

        assert [s["state"] for s in states] == ["FILLED", "FILLED", "REJECTED"]
        assert states[2]["reason"] == (
            "position limit of WIN: worst case long 3 exceeds max_position 2"
        )
        assert net_volume(fake) == Decimal(2)

    def test_resting_orders_count_before_they_fill(self) -> None:
        app, fake, _state = build_test_app(position_limits=WIN_TWO)
        quote(fake)
        with TypedTestClient(app) as http:
            resting = http.post(
                "/v1/orders", json=order("r-1", "BUY", "2", type="LIMIT", price="90")
            )
            more = http.post("/v1/orders", json=order("o-1", "BUY"))

        assert resting.json()["state"] == "ACKNOWLEDGED"
        assert (more.json()["state"], more.json()["reason"]) == (
            "REJECTED",
            "position limit of WIN: worst case long 3 exceeds max_position 2",
        )

    def test_a_sell_may_turn_a_long_into_a_short_within_the_limit(self) -> None:
        app, fake, _state = build_test_app(position_limits=WIN_TWO)
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY", "2"))
            too_far = http.post("/v1/orders", json=order("s-1", "SELL", "5"))
            within = http.post("/v1/orders", json=order("s-2", "SELL", "4"))

        assert too_far.json()["state"] == "REJECTED"
        assert within.json()["state"] == "FILLED"
        assert net_volume(fake) == Decimal(-2)

    def test_a_resting_close_that_names_a_position_still_counts(self) -> None:
        """Review finding: a protective stop naming the long, then the long
        closed by an unnamed sell, then another sell; the stop would fill
        into a short of four."""
        app, fake, _state = build_test_app(position_limits=WIN_TWO)
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY", "2"))
            ticket = http.get("/v1/positions").json()[0]["ticket"]
            stop = http.post(
                "/v1/orders",
                json=order("st-1", "SELL", "2", type="STOP", price="80", position_ticket=ticket),
            )
            flat = http.post("/v1/orders", json=order("s-1", "SELL", "2"))
            short = http.post("/v1/orders", json=order("s-2", "SELL", "2"))

        assert stop.json()["state"] == "ACKNOWLEDGED"
        assert flat.json()["state"] == "FILLED"
        assert (short.json()["state"], short.json()["reason"]) == (
            "REJECTED",
            "position limit of WIN: worst case short 4 exceeds max_position 2",
        )

    def test_an_order_resting_at_the_terminal_outside_the_journal_counts(self) -> None:
        app, fake, _state = build_test_app(position_limits=WIN_TWO)
        quote(fake)
        fake.order_send(
            NewOrderIntent(
                symbol=WINZ25,
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                price=Decimal(90),
                volume=Decimal(2),
                time_in_force=TimeInForce.DAY,
                filling_mode=FillingMode.RETURN,
                magic=0,
                comment="placed by hand",
            )
        )
        with TypedTestClient(app) as http:
            response = http.post("/v1/orders", json=order("o-1", "BUY"))

        assert response.json()["state"] == "REJECTED"
        assert "worst case long 3" in response.json()["reason"]

    def test_a_symbol_no_root_covers_is_refused(self) -> None:
        app, fake, _state = build_test_app(position_limits=WIN_TWO)
        quote(fake, PETR4)
        with TypedTestClient(app) as http:
            response = http.post("/v1/orders", json=order("o-1", "BUY", symbol=PETR4))

        assert (response.json()["state"], response.json()["reason"]) == (
            "REJECTED",
            f"no position limit covers {PETR4}",
        )
        assert fake.positions() == ()

    def test_without_a_configured_limit_positions_are_not_limited(self) -> None:
        app, fake, _state = build_test_app()
        quote(fake)
        with TypedTestClient(app) as http:
            states = [
                http.post("/v1/orders", json=order(f"o-{n}", "BUY")).json()["state"]
                for n in range(3)
            ]

        assert states == ["FILLED"] * 3

    def test_unreadable_positions_refuse_the_order(self) -> None:
        app, fake, _state = build_test_app(position_limits=WIN_TWO)
        quote(fake)
        original = fake.positions

        def unreadable(*, strict: bool = False) -> tuple[object, ...]:
            if strict:
                from mt5_bridge.mt5.errors import Mt5ConnectionLost

                raise Mt5ConnectionLost("positions_get returned None")
            return original()

        fake.positions = unreadable  # type: ignore[method-assign,assignment]
        with TypedTestClient(app) as http:
            response = http.post("/v1/orders", json=order("o-1", "BUY"))

        assert (response.json()["state"], response.json()["reason"]) == (
            "REJECTED",
            "orders or positions unreadable: terminal connection lost",
        )
        fake.positions = original  # type: ignore[method-assign]
        assert fake.positions() == ()


class TestHedging:
    def test_an_opposite_order_without_a_ticket_is_held_to_its_own_side(self) -> None:
        """Probe N4: on a hedging account 42 long and 42 short stood under a
        notional cap of 100, net zero."""
        app, fake, _state = build_test_app(
            position_limits=WIN_TWO, position_accounting=PositionAccounting.HEDGING
        )
        quote(fake)
        with TypedTestClient(app) as http:
            longs = [http.post("/v1/orders", json=order(f"b-{n}", "BUY")).json() for n in range(3)]
            shorts = [
                http.post("/v1/orders", json=order(f"s-{n}", "SELL")).json() for n in range(3)
            ]

        assert [s["state"] for s in longs] == ["FILLED", "FILLED", "REJECTED"]
        assert [s["state"] for s in shorts] == ["FILLED", "FILLED", "REJECTED"]
        assert len(fake.positions()) == 4


class TestReductionsAreNeverHeldBack:
    def test_a_close_by_ticket_passes_a_position_above_the_limit(self) -> None:
        """A position above the limit, opened outside the bridge or before the
        limit was lowered, must not be trapped."""
        app, fake, _state = build_test_app(
            position_limits=PositionLimits({"WIN": RootLimit(max_position=Decimal(1))})
        )
        quote(fake)
        fake.order_send(
            NewOrderIntent(
                symbol=WINZ25,
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                volume=Decimal(3),
                time_in_force=TimeInForce.DAY,
                filling_mode=FillingMode.RETURN,
                magic=0,
                comment="outside the bridge",
            )
        )
        with TypedTestClient(app) as http:
            ticket = http.get("/v1/positions").json()[0]["ticket"]
            adding = http.post("/v1/orders", json=order("o-1", "BUY"))
            partly = http.post("/v1/orders", json=order("c-1", "SELL", "1", position_ticket=ticket))
            unnamed = http.post("/v1/orders", json=order("s-1", "SELL", "1"))

        assert adding.json()["state"] == "REJECTED"
        assert partly.json()["state"] == "FILLED"
        assert unnamed.json()["state"] == "FILLED"  # it lowers the long as well
        assert net_volume(fake) == Decimal(1)

    def test_flatten_closes_whatever_the_limit(self) -> None:
        clock = FixedClock(NOW_MS)
        app, fake, state = build_test_app(
            clock=clock, position_limits=WIN_TWO, dead_man_timeout_seconds=1
        )
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY", "2"))
            http.post("/v1/heartbeat")
            clock.advance(5)
            asyncio.run(sweep_dead_man_once(state))
            http.post("/v1/kill-switch", json={"action": "FLATTEN"})

        assert fake.positions() == ()
