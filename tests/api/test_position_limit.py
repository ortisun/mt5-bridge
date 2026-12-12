"""The position limit per root through the running app (plan §107): orders
that would let a side of a root exceed ``max_position`` are journaled as
REJECTED with the reason, and nothing reaches the terminal."""

import asyncio
from decimal import Decimal

import pytest

from mt5_bridge.api.background import sweep_dead_man_once
from mt5_bridge.core.position_limits import PositionLimits, RootLimit
from mt5_bridge.mt5.errors import Mt5ConnectionLost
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


WIN_SIZED = PositionLimits(
    {
        "WIN": RootLimit(
            max_position=Decimal(10), max_order=Decimal(2), max_traded_per_day=Decimal(4)
        )
    }
)


class TestOrderSize:
    def test_an_order_above_max_order_is_refused_and_one_at_it_fills(self) -> None:
        app, fake, _state = build_test_app(position_limits=WIN_SIZED)
        quote(fake)
        with TypedTestClient(app) as http:
            big = http.post("/v1/orders", json=order("o-1", "BUY", "3")).json()
            at_cap = http.post("/v1/orders", json=order("o-2", "BUY", "2")).json()

        assert (big["state"], big["reason"]) == (
            "REJECTED",
            "order size of WIN: 3 exceeds max_order 2",
        )
        assert at_cap["state"] == "FILLED"

    def test_a_close_by_ticket_is_not_held_to_max_order(self) -> None:
        roomy = PositionLimits({"WIN": RootLimit(max_position=Decimal(10), max_order=Decimal(5))})
        app, fake, _state = build_test_app(position_limits=roomy)
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY", "5"))
            http.post("/v1/orders", json=order("o-2", "BUY", "5"))
            # Two orders of 5 hold 10; the close of all 10 is above max_order.
            (position,) = fake.positions()
            close = http.post(
                "/v1/orders", json=order("c-1", "SELL", "10", position_ticket=position.ticket)
            ).json()

        assert close["state"] == "FILLED"
        assert fake.positions() == ()


class TestTradedPerDay:
    def test_entries_and_exits_count_until_the_day_cap(self) -> None:
        app, fake, _state = build_test_app(position_limits=WIN_SIZED)
        quote(fake)
        with TypedTestClient(app) as http:
            states = [
                http.post("/v1/orders", json=order(f"o-{n}", side)).json()
                for n, side in enumerate(["BUY", "SELL", "BUY", "SELL", "BUY"])
            ]

        assert [s["state"] for s in states] == ["FILLED"] * 4 + ["REJECTED"]
        assert states[4]["reason"] == (
            "traded per day of WIN: 4 traded and 0 working, 5 with this order, "
            "exceeds max_traded_per_day 4"
        )

    def test_working_orders_count_as_if_they_filled(self) -> None:
        app, fake, _state = build_test_app(position_limits=WIN_SIZED)
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("r-1", "BUY", "2", type="LIMIT", price="90"))
            http.post("/v1/orders", json=order("r-2", "SELL", "2", type="LIMIT", price="120"))
            more = http.post("/v1/orders", json=order("o-1", "BUY")).json()

        assert more["state"] == "REJECTED"
        assert more["reason"].startswith("traded per day of WIN: 0 traded and 4 working")

    def test_a_new_trading_day_starts_from_zero(self) -> None:
        clock = FixedClock(NOW_MS)
        app, fake, _state = build_test_app(position_limits=WIN_SIZED, clock=clock)
        quote(fake)
        with TypedTestClient(app) as http:
            for n, side in enumerate(["BUY", "SELL", "BUY", "SELL"]):
                http.post("/v1/orders", json=order(f"d1-{n}", side))
            # NOW_MS is 19:13 in São Paulo; six hours later it is the next day.
            clock.advance(6 * 3600)
            quote(fake)
            next_day = http.post("/v1/orders", json=order("d2-0", "BUY")).json()

        assert next_day["state"] == "FILLED"

    def test_unreadable_deals_refuse_the_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        app, fake, _state = build_test_app(position_limits=WIN_SIZED)
        quote(fake)

        def unreadable(*_args: object, **_kwargs: object) -> tuple[()]:
            raise Mt5ConnectionLost("history_deals_get failed")

        monkeypatch.setattr(fake, "history_deals", unreadable)
        with TypedTestClient(app) as http:
            refused = http.post("/v1/orders", json=order("o-1", "BUY")).json()

        assert (refused["state"], refused["reason"]) == (
            "REJECTED",
            "deals unreadable: terminal connection lost",
        )
        assert fake.positions() == ()

    def test_a_close_by_ticket_passes_the_day_cap(self) -> None:
        app, fake, _state = build_test_app(position_limits=WIN_SIZED)
        quote(fake)
        with TypedTestClient(app) as http:
            for n, side in enumerate(["BUY", "SELL", "BUY", "BUY"]):
                http.post("/v1/orders", json=order(f"o-{n}", side))
            (position,) = fake.positions()
            close = http.post(
                "/v1/orders", json=order("c-1", "SELL", "2", position_ticket=position.ticket)
            ).json()

        assert close["state"] == "FILLED"


def test_refusals_of_the_bridge_leave_the_order_rate_to_the_orders_that_follow() -> None:
    """A client looping on refused orders must not use up the minute's rate."""
    from mt5_bridge.core.limits_guard import LimitsConfig

    two_a_minute = LimitsConfig(
        symbol_allowlist=frozenset({WINZ25}),
        max_volume_per_order=Decimal(10),
        max_orders_per_minute=2,
        max_open_notional=Decimal(10_000_000),
        max_daily_loss=Decimal(10_000_000),
    )
    app, fake, _state = build_test_app(limits_config=two_a_minute)
    quote(fake)
    with TypedTestClient(app) as http:
        refused = [
            http.post("/v1/orders", json=order(f"x-{n}", "BUY", symbol=PETR4)).json()
            for n in range(3)
        ]
        allowed = [http.post("/v1/orders", json=order(f"o-{n}", "BUY")).json() for n in range(3)]

    assert [r["state"] for r in refused] == ["REJECTED"] * 3
    assert [a["state"] for a in allowed] == ["FILLED", "FILLED", "REJECTED"]
