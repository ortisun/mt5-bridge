"""An amend passes the controls of a new order (plan §107): the kill switch,
an account switch, a dropped terminal, the clock, an UNKNOWN order of the
symbol, and the limits at the new price. The journal counts the order's
exposure at the price the terminal holds."""

import asyncio
import threading
from decimal import Decimal
from typing import Any

import pytest

from mt5_bridge.api.app_state import AppState
from mt5_bridge.core.kill_switch import KillSwitch, KillSwitchAction
from mt5_bridge.core.limits_guard import LimitsConfig
from mt5_bridge.core.limits_state_provider import compute_limits_state
from mt5_bridge.core.oms_state import BridgeOrderState
from mt5_bridge.core.order_service import OrderNotAmendable
from mt5_bridge.mt5.errors import Mt5ConnectionLost
from mt5_bridge.mt5.fake_client import FakeMt5Client
from mt5_bridge.mt5.models import (
    ModifyOrderRequest,
    OrderSendResult,
    OrderSide,
    OrderType,
    TimeInForce,
)
from mt5_bridge.mt5.retcodes import Mt5RetCode

from testkit.app_builder import build_test_app, build_test_app_state
from testkit.fixtures import WINZ25
from testkit.http_client import TypedTestClient

# WINZ25's point is worth 0.20 (tick value 1.00 over a tick of 5): one
# contract at 100 is 20 of open notional, at 140 it is 28, at 160 it is 32.
NOTIONAL_30 = LimitsConfig(
    symbol_allowlist=None,
    max_volume_per_order=Decimal(10),
    max_orders_per_minute=1000,
    max_open_notional=Decimal(30),
    max_daily_loss=Decimal(10_000_000),
)


def limit_order(client_order_id: str = "lim-1", **fields: object) -> dict[str, object]:
    body: dict[str, object] = {
        "client_order_id": client_order_id,
        "symbol": WINZ25,
        "side": "BUY",
        "type": "LIMIT",
        "price": "100",
        "volume": "1",
        "time_in_force": "DAY",
    }
    body.update(fields)
    return body


def resting_price(fake: FakeMt5Client) -> Decimal:
    (order,) = fake.orders()
    return order.price_open


def open_notional(state: AppState) -> Decimal:
    return compute_limits_state(
        journal=state.journal, equity_tracker=state.equity_tracker, clock=state.clock
    ).open_notional


def problem(response: Any) -> tuple[int, str, str]:
    body = response.json()
    return response.status_code, body["code"], body["detail"]


class TestGates:
    def test_the_kill_switch_refuses_every_amend_and_cancel_still_works(self) -> None:
        app, _fake, state = build_test_app()
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=limit_order())
            state.kill_switch.activate(
                KillSwitchAction.HALT_NEW_ORDERS, reason="test", now=state.clock.now_utc()
            )
            moved = http.patch("/v1/orders/lim-1", json={"price": "95"})
            protected = http.patch("/v1/orders/lim-1", json={"stop_loss": "80"})
            canceled = http.delete("/v1/orders/lim-1")

        assert problem(moved)[:2] == (409, "AmendRefused")
        assert "kill switch engaged" in problem(moved)[2]
        assert problem(protected)[:2] == (409, "AmendRefused")
        assert canceled.status_code == 200
        assert canceled.json()["state"] == "CANCELED"

    def test_an_account_switch_refuses_an_amend(self) -> None:
        app, fake, state = build_test_app()
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=limit_order())
            state.order_service.begin_account_switch()
            response = http.patch("/v1/orders/lim-1", json={"price": "95"})

        assert problem(response)[:2] == (409, "AmendRefused")
        assert resting_price(fake) == Decimal(100)

    def test_a_dropped_terminal_is_unavailable(self) -> None:
        app, fake, state = build_test_app()
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=limit_order())
            state.terminal_watchdog_state.connected = False
            response = http.patch("/v1/orders/lim-1", json={"price": "95"})

        assert problem(response)[:2] == (503, "TerminalUnavailable")
        assert resting_price(fake) == Decimal(100)

    def test_a_drifting_clock_is_unavailable(self) -> None:
        app, fake, state = build_test_app()
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=limit_order())
            state.clock_drift_state.drift_seconds = 1_000.0
            response = http.patch("/v1/orders/lim-1", json={"price": "95"})

        assert problem(response)[:2] == (503, "ClockDriftExceeded")
        assert resting_price(fake) == Decimal(100)

    def test_an_unknown_order_of_the_symbol_refuses_an_amend(self) -> None:
        app, _fake, state = build_test_app()
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=limit_order())
            http.post("/v1/orders", json=limit_order("lim-2", price="90"))
            with state.journal.db.transaction() as conn:
                state.journal.mark_unknown(
                    conn, client_order_id="lim-2", reason="test", now=state.clock.now_utc()
                )
            response = http.patch("/v1/orders/lim-1", json={"price": "95"})

        assert problem(response)[:2] == (409, "AmendRefused")
        assert "UNKNOWN" in problem(response)[2]

    def test_the_kill_switch_engaged_after_the_first_checks_still_stops_the_modify(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, fake, state = build_test_app()
        answers = iter([False, True])
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=limit_order())

            def blocks(_self: KillSwitch) -> bool:
                return next(answers)

            monkeypatch.setattr(KillSwitch, "blocks_new_orders", blocks)
            response = http.patch("/v1/orders/lim-1", json={"price": "95"})

        assert problem(response)[:2] == (409, "AmendRefused")
        assert resting_price(fake) == Decimal(100)
        entry = state.journal.get_no_transaction("lim-1")
        assert entry is not None
        assert (entry.price, entry.notional_price) == (Decimal(100), None)


class TestLimitsAtTheNewPrice:
    def test_a_move_within_the_limit_is_counted_at_the_new_price(self) -> None:
        app, fake, state = build_test_app(limits_config=NOTIONAL_30)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=limit_order())
            response = http.patch("/v1/orders/lim-1", json={"price": "140"})

        # 28 alone fits under 30; the old 20 is not added to it.
        assert response.status_code == 200
        assert resting_price(fake) == Decimal(140)
        assert open_notional(state) == Decimal("28.0")
        assert response.json()["price"] == "140"

    def test_a_move_past_the_limit_is_refused_and_changes_nothing(self) -> None:
        app, fake, state = build_test_app(limits_config=NOTIONAL_30)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=limit_order())
            response = http.patch("/v1/orders/lim-1", json={"price": "160"})

        assert problem(response)[:2] == (409, "AmendRefused")
        assert "notional" in problem(response)[2]
        assert resting_price(fake) == Decimal(100)
        assert open_notional(state) == Decimal("20.0")

    def test_a_stop_limit_is_bounded_by_its_higher_price(self) -> None:
        app, _fake, state = build_test_app(limits_config=NOTIONAL_30)
        with TypedTestClient(app) as http:
            http.post(
                "/v1/orders",
                json=limit_order("sl-1", type="STOP_LIMIT", price="100", stop_limit_price="105"),
            )
            refused = http.patch("/v1/orders/sl-1", json={"stop_limit_price": "160"})
            accepted = http.patch("/v1/orders/sl-1", json={"stop_limit_price": "145"})

        assert problem(refused)[:2] == (409, "AmendRefused")
        assert accepted.status_code == 200
        entry = state.journal.get_no_transaction("sl-1")
        assert entry is not None
        assert (entry.price, entry.stop_limit_price, entry.notional_price) == (
            Decimal(100),
            Decimal(145),
            Decimal(145),
        )

    def test_a_protection_only_amend_skips_the_limits(self) -> None:
        tight = LimitsConfig(
            symbol_allowlist=None,
            max_volume_per_order=Decimal(10),
            max_orders_per_minute=1000,
            max_open_notional=Decimal(30),
            max_daily_loss=Decimal(10_000_000),
        )
        app, _fake, _state = build_test_app(limits_config=tight)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=limit_order())
            http.post("/v1/orders", json=limit_order("lim-2", price="45"))
            # 20 + 9 = 29 of 30: no room for a price move, but a stop loss changes no exposure.
            response = http.patch("/v1/orders/lim-1", json={"stop_loss": "80"})

        assert response.status_code == 200


class TestTheTerminalAnswer:
    def test_a_refused_modify_keeps_the_old_prices(self, monkeypatch: pytest.MonkeyPatch) -> None:
        app, fake, state = build_test_app()
        refused = OrderSendResult(
            retcode=Mt5RetCode.INVALID_PRICE,
            order=None,
            deal=None,
            volume=Decimal(0),
            price=Decimal(0),
            comment="invalid price",
        )
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=limit_order())

            def refuse(_request: object) -> OrderSendResult:
                return refused

            monkeypatch.setattr(fake, "modify_order", refuse)
            http.patch("/v1/orders/lim-1", json={"price": "140"})

        entry = state.journal.get_no_transaction("lim-1")
        assert entry is not None
        assert (entry.price, entry.notional_price) == (Decimal(100), None)

    def test_a_lost_answer_counts_the_higher_price(self, monkeypatch: pytest.MonkeyPatch) -> None:
        app, fake, state = build_test_app()

        def lost(_request: object) -> OrderSendResult:
            raise Mt5ConnectionLost("lost")

        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=limit_order())
            monkeypatch.setattr(fake, "modify_order", lost)
            response = http.patch("/v1/orders/lim-1", json={"price": "140"})

        assert response.json()["state"] == "UNKNOWN"
        entry = state.journal.get_no_transaction("lim-1")
        assert entry is not None
        assert entry.notional_price == Decimal(140)

    def test_a_placed_answer_keeps_the_higher_price(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """PLACED accepts the amend without saying it is applied yet."""
        app, fake, state = build_test_app()
        applied = fake.modify_order

        def placed(request: ModifyOrderRequest) -> OrderSendResult:
            applied(request)
            return OrderSendResult(
                retcode=Mt5RetCode.PLACED,
                order=request.ticket,
                deal=None,
                volume=Decimal(0),
                price=Decimal(0),
                comment="placed",
            )

        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=limit_order())
            monkeypatch.setattr(fake, "modify_order", placed)
            response = http.patch("/v1/orders/lim-1", json={"price": "140"})

        assert response.json()["state"] == "ACKNOWLEDGED"
        assert open_notional(state) == Decimal("28.0")

    def test_an_amend_never_reopens_an_order_that_filled_meanwhile(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, fake, state = build_test_app()

        def filled_then_refused(_request: object) -> OrderSendResult:
            with state.journal.db.transaction() as conn:
                state.journal.record_result(
                    conn,
                    client_order_id="lim-1",
                    state=BridgeOrderState.FILLED,
                    ticket=None,
                    mt5_retcode=None,
                    mt5_last_error=None,
                    reason="filled",
                    now=state.clock.now_utc(),
                )
            return OrderSendResult(
                retcode=Mt5RetCode.INVALID,
                order=None,
                deal=None,
                volume=Decimal(0),
                price=Decimal(0),
                comment="order not open",
            )

        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=limit_order())
            monkeypatch.setattr(fake, "modify_order", filled_then_refused)
            response = http.patch("/v1/orders/lim-1", json={"price": "140"})

        assert response.json()["state"] == "FILLED"


@pytest.mark.asyncio
async def test_a_second_amend_of_the_same_order_waits_for_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two amends of one order at once: the second is refused, so neither
    can restore prices over the other's."""
    state, fake = build_test_app_state()
    service = state.order_service
    await service.submit_order(
        client_order_id="lim-1",
        symbol=WINZ25,
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        price=Decimal(100),
        volume=Decimal(1),
        time_in_force=TimeInForce.DAY,
    )
    release = threading.Event()
    applied = fake.modify_order

    def slow(request: ModifyOrderRequest) -> OrderSendResult:
        release.wait(5)
        return applied(request)

    monkeypatch.setattr(fake, "modify_order", slow)
    try:
        first = asyncio.create_task(service.amend_order("lim-1", price=Decimal(140)))
        await asyncio.sleep(0.05)
        with pytest.raises(OrderNotAmendable, match="already in progress"):
            await service.amend_order("lim-1", price=Decimal(110))
        release.set()
        amended = await first
    finally:
        release.set()
        state.worker.stop()

    assert amended.price == Decimal(140)
