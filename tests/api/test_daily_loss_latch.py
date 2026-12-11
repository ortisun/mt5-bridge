"""The daily-loss latch in the running bridge: the equity snapshot halts new
orders at the limit, and a close of the open position still goes (plan
§107). The 2026-12 risk audit found the daily loss to be a threshold that
reopened when equity recovered."""

import asyncio
import dataclasses
from decimal import Decimal

from mt5_bridge.api.background import snapshot_equity_once
from mt5_bridge.mt5.fake_client import FakeMt5Client

from testkit.app_builder import NOW_MS, build_test_app, permissive_limits_config
from testkit.clock import FixedClock
from testkit.fixtures import WINZ25
from testkit.http_client import TypedTestClient

START = Decimal("100000.00")


def order(client_order_id: str, side: str, **fields: object) -> dict[str, object]:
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


def test_a_loss_at_the_limit_halts_new_orders_and_lets_the_close_through() -> None:
    app, fake, state = build_test_app(
        limits_config=dataclasses.replace(permissive_limits_config(), max_daily_loss=Decimal(500))
    )
    quote(fake)
    with TypedTestClient(app) as http:
        http.post("/v1/orders", json=order("o-1", "BUY"))
        ticket = http.get("/v1/positions").json()[0]["ticket"]
        fake.set_equity(START - 600)
        asyncio.run(snapshot_equity_once(state))
        fake.set_equity(START + 50)  # equity recovers: the latch holds
        asyncio.run(snapshot_equity_once(state))
        refused = http.post("/v1/orders", json=order("o-2", "BUY")).json()
        closed = http.post("/v1/orders", json=order("c-1", "SELL", position_ticket=ticket)).json()

    status = state.kill_switch.status()
    assert status.state.value == "HALTED"
    assert (status.reason or "").startswith("daily loss 600.00 reached max_daily_loss 500")
    assert (refused["state"], refused["reason"]) == ("REJECTED", "kill switch engaged")
    assert closed["state"] == "FILLED"


def test_a_reading_of_another_account_is_dropped() -> None:
    app, fake, state = build_test_app(
        limits_config=dataclasses.replace(permissive_limits_config(), max_daily_loss=Decimal(500))
    )
    with TypedTestClient(app):
        other = dataclasses.replace(fake.account_info(), login=999, equity=START - 600)
        fake._account = other  # pyright: ignore[reportPrivateUsage]
        asyncio.run(snapshot_equity_once(state))

    assert state.kill_switch.status().state.value == "NORMAL"
    assert state.equity_tracker.current_equity == START
    # Dropped, not recorded: the evidence ages and LimitsGuard fails closed.
    assert state.equity_tracker.last_recorded_at is None


def test_the_running_bridge_rolls_the_baseline_over_at_the_days_end() -> None:
    clock = FixedClock(NOW_MS)
    app, fake, state = build_test_app(
        clock=clock,
        limits_config=dataclasses.replace(permissive_limits_config(), max_daily_loss=Decimal(500)),
    )
    with TypedTestClient(app):
        fake.set_equity(START - 400)
        asyncio.run(snapshot_equity_once(state))
        clock.advance(24 * 3600)
        asyncio.run(snapshot_equity_once(state))
        fake.set_equity(START - 800)
        asyncio.run(snapshot_equity_once(state))

    assert state.equity_tracker.daily_loss() == Decimal(400)
    assert state.kill_switch.status().state.value == "NORMAL"


def test_a_drifting_clock_holds_the_baseline() -> None:
    clock = FixedClock(NOW_MS)
    app, fake, state = build_test_app(clock=clock)
    with TypedTestClient(app):
        fake.set_equity(START - 400)
        state.clock_drift_state.drift_seconds = 5154.0
        clock.advance(24 * 3600)
        asyncio.run(snapshot_equity_once(state))

    assert state.equity_tracker.daily_loss() == Decimal(400)
