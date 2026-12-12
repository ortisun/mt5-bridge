"""Hedging accounts: closing a position by its ticket, close-by, a position's
protections, FLATTEN by position, and the positions stream channel."""

import asyncio
import dataclasses
from decimal import Decimal
from typing import Any

import pytest

from mt5_bridge.api.background import sweep_dead_man_once
from mt5_bridge.mt5.errors import Mt5ConnectionLost
from mt5_bridge.mt5.fake_client import FakeMt5Client
from mt5_bridge.mt5.models import (
    ModifyPositionRequest,
    Mt5RetCode,
    NewOrderIntent,
    OrderSendResult,
    OrderSide,
    OrderType,
    PositionAccounting,
)

from testkit.app_builder import NOW_MS, build_test_app
from testkit.clock import FixedClock
from testkit.contracts import (
    assert_conforms,
    load_openapi,
    load_ws_schema,
    openapi_schema_validator,
    ws_schema_validator,
)
from testkit.fixtures import WINZ25
from testkit.http_client import TypedTestClient

OPENAPI = load_openapi()
HEDGING = PositionAccounting.HEDGING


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


def quote(fake: FakeMt5Client) -> None:
    fake.set_tick(WINZ25, bid=Decimal(100), ask=Decimal(105), last=Decimal(100), volume=Decimal(1))


def open_position(http: TypedTestClient, client_order_id: str, side: str, volume: str = "1") -> int:
    response = http.post("/v1/orders", json=order(client_order_id, side, volume))
    assert response.json()["state"] == "FILLED", response.json()
    tickets = [p["ticket"] for p in http.get("/v1/positions").json()]
    return max(tickets)


def hedging_app(clock: FixedClock | None = None) -> tuple[Any, FakeMt5Client, Any]:
    app, fake, state = build_test_app(clock=clock, position_accounting=HEDGING)
    quote(fake)
    return app, fake, state


class TestClosingByTicket:
    def test_an_opposite_order_without_a_ticket_opens_a_second_position(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            open_position(http, "o-1", "BUY")
            open_position(http, "o-2", "SELL")
            positions = http.get("/v1/positions").json()

        assert sorted(p["side"] for p in positions) == ["BUY", "SELL"]

    def test_naming_the_position_closes_it_and_leaves_the_others(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            first = open_position(http, "o-1", "BUY")
            second = open_position(http, "o-2", "BUY")
            closed = http.post("/v1/orders", json=order("c-1", "SELL", position_ticket=first))
            positions = http.get("/v1/positions").json()

        body = closed.json()
        assert (body["state"], body["position_ticket"]) == ("FILLED", first)
        assert [p["ticket"] for p in positions] == [second]
        assert_conforms(openapi_schema_validator(OPENAPI, "Order"), body)

    def test_an_order_that_does_not_fit_the_position_is_rejected_with_the_reason(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY", "2")
            same_side = http.post("/v1/orders", json=order("c-1", "BUY", position_ticket=ticket))
            too_much = http.post(
                "/v1/orders", json=order("c-2", "SELL", "3", position_ticket=ticket)
            )
            unknown = http.post(
                "/v1/orders", json=order("c-3", "SELL", position_ticket=ticket + 99)
            )

        assert same_side.json()["state"] == "REJECTED"
        assert "must be opposite" in same_side.json()["reason"]
        assert "exceeds" in too_much.json()["reason"]
        assert "is not open" in unknown.json()["reason"]

    def test_a_closing_order_needs_no_fresh_quote(self) -> None:
        clock = FixedClock(NOW_MS)
        app, _fake, _state = hedging_app(clock)
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY")
            clock.advance(60)  # the quote is now stale
            opening = http.post("/v1/orders", json=order("o-2", "BUY"))
            closing = http.post("/v1/orders", json=order("c-1", "SELL", position_ticket=ticket))

        assert opening.json()["state"] == "REJECTED"
        assert closing.json()["state"] == "FILLED"

    @pytest.mark.parametrize("action", ["HALT_NEW_ORDERS", "CANCEL_ALL"])
    def test_a_market_close_of_a_named_position_passes_the_kill_switch(self, action: str) -> None:
        """A client whose kill switch latched (a dead-man expiry, an operator's
        halt) must still be able to leave its position: the order only lowers
        exposure, and nothing else could close it but the broker or a person."""
        app, _fake, state = hedging_app()
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY", "2")
            http.post("/v1/kill-switch", json={"action": action})
            closing = http.post(
                "/v1/orders", json=order("c-1", "SELL", "2", position_ticket=ticket)
            )
            positions = http.get("/v1/positions").json()

        assert closing.json()["state"] == "FILLED"
        assert positions == []
        assert state.kill_switch.status().state.value != "NORMAL"  # still latched

    def test_the_kill_switch_still_blocks_what_is_not_a_market_close_of_a_named_position(
        self,
    ) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY", "2")
            http.post("/v1/kill-switch", json={"action": "HALT_NEW_ORDERS"})
            opening = http.post("/v1/orders", json=order("o-2", "BUY"))
            unnamed = http.post("/v1/orders", json=order("c-1", "SELL"))
            resting = http.post(
                "/v1/orders",
                json=order("c-2", "SELL", type="LIMIT", price="200", position_ticket=ticket),
            )
            too_much = http.post(
                "/v1/orders", json=order("c-3", "SELL", "3", position_ticket=ticket)
            )

        for refused in (opening, unnamed, resting):
            assert (refused.json()["state"], refused.json()["reason"]) == (
                "REJECTED",
                "kill switch engaged",
            )
        assert too_much.json()["state"] == "REJECTED"
        assert "exceeds" in too_much.json()["reason"]

    def test_flatten_closes_every_position_by_its_ticket(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            open_position(http, "o-1", "BUY")
            open_position(http, "o-2", "BUY", "2")
            open_position(http, "o-3", "SELL")
            http.post("/v1/kill-switch", json={"action": "FLATTEN"})
            positions = http.get("/v1/positions").json()

        assert positions == []


class TestCloseBy:
    def test_two_opposite_positions_close_for_the_smaller_volume(self) -> None:
        app, _fake, state = hedging_app()
        with TypedTestClient(app) as http:
            long = open_position(http, "o-1", "BUY", "3")
            short = open_position(http, "o-2", "SELL", "1")
            response = http.post(
                f"/v1/positions/{long}/close-by",
                json={"client_order_id": "cb-1", "opposite_ticket": short},
            )
            positions = http.get("/v1/positions").json()
            now = int(state.clock.now_utc().timestamp())
            deals = http.get(
                "/v1/history/deals", params={"from_epoch": now - 60, "to_epoch": now + 60}
            ).json()

        body = response.json()
        assert response.status_code == 201
        assert (body["order_type"], body["state"], body["volume"], body["side"]) == (
            "CLOSE_BY",
            "FILLED",
            "1",
            "SELL",
        )
        assert (body["position_ticket"], body["position_by_ticket"]) == (long, short)
        assert [(p["ticket"], p["volume"]) for p in positions] == [(long, "2")]
        assert sorted(
            (d["position_ticket"], d["entry"]) for d in deals if d["entry"] == "OUT_BY"
        ) == [
            (long, "OUT_BY"),
            (short, "OUT_BY"),
        ]
        assert_conforms(openapi_schema_validator(OPENAPI, "Order"), body)

    def test_a_repeat_returns_the_record_even_once_the_positions_are_gone(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            long = open_position(http, "o-1", "BUY")
            short = open_position(http, "o-2", "SELL")
            body = {"client_order_id": "cb-1", "opposite_ticket": short}
            first = http.post(f"/v1/positions/{long}/close-by", json=body)
            again = http.post(f"/v1/positions/{long}/close-by", json=body)
            other = http.post(
                f"/v1/positions/{long}/close-by",
                json={"client_order_id": "cb-1", "opposite_ticket": short + 1},
            )

        assert (first.status_code, again.status_code) == (201, 200)
        assert again.json() == first.json()
        assert other.status_code == 409
        assert other.json()["code"] == "IdempotencyConflict"

    def test_a_close_by_passes_the_kill_switch(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            long = open_position(http, "o-1", "BUY", "2")
            short = open_position(http, "o-2", "SELL", "2")
            http.post("/v1/kill-switch", json={"action": "CANCEL_ALL"})
            response = http.post(
                f"/v1/positions/{long}/close-by",
                json={"client_order_id": "cb-1", "opposite_ticket": short},
            )
            positions = http.get("/v1/positions").json()

        assert response.json()["state"] == "FILLED"
        assert positions == []

    def test_positions_on_the_same_side_are_a_position_state_conflict(self) -> None:
        app, _fake, state = hedging_app()
        with TypedTestClient(app) as http:
            first = open_position(http, "o-1", "BUY")
            second = open_position(http, "o-2", "BUY")
            response = http.post(
                f"/v1/positions/{first}/close-by",
                json={"client_order_id": "cb-1", "opposite_ticket": second},
            )

        assert response.status_code == 409
        assert response.json()["code"] == "PositionStateConflict"
        assert state.journal.get_no_transaction("cb-1") is None

    def test_an_unknown_position_is_not_found(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY")
            response = http.post(
                f"/v1/positions/{ticket}/close-by",
                json={"client_order_id": "cb-1", "opposite_ticket": 424242},
            )

        assert response.status_code == 404
        assert response.json()["code"] == "PositionNotFound"

    def test_the_same_ticket_twice_is_a_validation_problem(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY")
            response = http.post(
                f"/v1/positions/{ticket}/close-by",
                json={"client_order_id": "cb-1", "opposite_ticket": ticket},
            )

        assert response.status_code == 422
        assert response.json()["errors"][0]["pointer"] == "#/opposite_ticket"

    def test_a_netting_account_has_no_close_by(self) -> None:
        app, fake, _state = build_test_app()
        quote(fake)
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY")
            response = http.post(
                f"/v1/positions/{ticket}/close-by",
                json={"client_order_id": "cb-1", "opposite_ticket": ticket + 1},
            )

        assert response.status_code == 409
        assert response.json()["code"] == "UnsupportedVenueCapability"

    def test_close_by_cannot_be_submitted_as_a_plain_order(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            response = http.post("/v1/orders", json=order("x-1", "BUY", type="CLOSE_BY"))

        assert response.status_code == 422
        assert response.json()["errors"][0]["pointer"] == "#/type"


def lose_the_close_by_response(fake: FakeMt5Client, *, executed: bool) -> None:
    """The close-by reaches the terminal (or not) and the answer is lost."""
    original = fake.order_send

    def send(intent: NewOrderIntent) -> OrderSendResult:
        if intent.order_type is OrderType.CLOSE_BY:
            if executed:
                original(intent)
            raise Mt5ConnectionLost("lost response")
        return original(intent)

    fake.order_send = send  # type: ignore[method-assign]


class TestCloseByReconciliation:
    """The terminal's order lists leave close-by orders out: an UNKNOWN
    close-by is decided from its OUT_BY deals and the two positions."""

    def lost_close_by(self, http: TypedTestClient, fake: FakeMt5Client, *, executed: bool) -> None:
        long = open_position(http, "o-1", "BUY", "2")
        short = open_position(http, "o-2", "SELL", "1")
        lose_the_close_by_response(fake, executed=executed)
        response = http.post(
            f"/v1/positions/{long}/close-by",
            json={"client_order_id": "cb-1", "opposite_ticket": short},
        )
        assert response.json()["state"] == "UNKNOWN"

    def test_an_executed_close_by_is_filled_with_its_order_ticket(self) -> None:
        app, fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            self.lost_close_by(http, fake, executed=True)
            reconciled = http.post("/v1/orders/cb-1/reconcile").json()
            unblocked = http.post("/v1/orders", json=order("o-3", "BUY"))

        assert reconciled["state"] == "FILLED"
        assert reconciled["ticket"] is not None
        assert reconciled["reason"] == "reconciled from the close-by deals"
        assert unblocked.json()["state"] == "FILLED"

    def test_a_close_by_that_never_ran_is_rejected(self) -> None:
        app, fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            self.lost_close_by(http, fake, executed=False)
            reconciled = http.post("/v1/orders/cb-1/reconcile").json()
            positions = http.get("/v1/positions").json()

        assert reconciled["state"] == "REJECTED"
        assert "both positions are still open" in reconciled["reason"]
        assert len(positions) == 2


class TestProtections:
    def test_a_merge_patch_sets_keeps_and_removes(self) -> None:
        app, _fake, state = hedging_app()
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY")
            set_both = http.patch(
                f"/v1/positions/{ticket}", json={"stop_loss": "90", "take_profit": "130"}
            )
            keep_tp = http.patch(f"/v1/positions/{ticket}", json={"stop_loss": "95"})
            remove_tp = http.patch(f"/v1/positions/{ticket}", json={"take_profit": None})
            read = http.get(f"/v1/positions/{ticket}")

        assert (set_both.json()["stop_loss"], set_both.json()["take_profit"]) == ("90", "130")
        assert (keep_tp.json()["stop_loss"], keep_tp.json()["take_profit"]) == ("95", "130")
        assert (remove_tp.json()["stop_loss"], remove_tp.json()["take_profit"]) == ("95", None)
        assert read.json() == remove_tp.json()
        assert_conforms(openapi_schema_validator(OPENAPI, "Position"), read.json())
        assert [row.method for row in state.audit.list_no_transaction()][-3:] == ["PATCH"] * 3

    def test_protections_can_be_set_while_the_kill_switch_is_engaged(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY")
            http.post("/v1/kill-switch", json={"action": "HALT_NEW_ORDERS"})
            response = http.patch(f"/v1/positions/{ticket}", json={"stop_loss": "90"})

        assert response.status_code == 200

    def test_a_price_that_is_not_positive_is_located_in_the_body(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY")
            response = http.patch(f"/v1/positions/{ticket}", json={"stop_loss": "0"})

        assert response.status_code == 422
        assert response.json()["errors"][0]["pointer"] == "#/stop_loss"

    def test_an_unknown_position_is_not_found(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            response = http.patch("/v1/positions/424242", json={"stop_loss": "90"})
            read = http.get("/v1/positions/424242")

        assert (response.status_code, read.status_code) == (404, 404)

    def test_a_refusal_by_the_trade_server_carries_its_retcode(self) -> None:
        app, fake, _state = hedging_app()

        def refuse(request: ModifyPositionRequest) -> OrderSendResult:
            del request
            return OrderSendResult(
                retcode=Mt5RetCode.INVALID_STOPS,
                order=None,
                deal=None,
                volume=Decimal(0),
                price=Decimal(0),
                comment="invalid stops",
            )

        fake.modify_position = refuse  # type: ignore[method-assign]
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY")
            response = http.patch(f"/v1/positions/{ticket}", json={"stop_loss": "104"})

        body = response.json()
        assert response.status_code == 409
        assert (body["code"], body["mt5_retcode"]) == ("TradeRequestRejected", 10016)


def next_positions_message(ws: Any) -> dict[str, Any]:
    """The next positions message; a ping makes the server publish, and its
    pong (which may come first) is skipped."""
    ws.send_json({"op": "ping"})
    while True:
        message: dict[str, Any] = ws.receive_json()
        if message["metadata"]["event_code"] == "positions":
            return message


class TestPositionsChannel:
    def test_open_change_and_close_are_each_published_once(self) -> None:
        app, _fake, _state = hedging_app()
        validator = ws_schema_validator(load_ws_schema(), "StreamEnvelope")
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY")
            with http.websocket_connect("/v1/stream") as ws:
                ws.send_json({"op": "subscribe", "channel": "positions"})
                opened = ws.receive_json()
                http.patch(f"/v1/positions/{ticket}", json={"stop_loss": "90"})
                changed = next_positions_message(ws)
                http.post("/v1/orders", json=order("c-1", "SELL", position_ticket=ticket))
                closed = next_positions_message(ws)

        payloads = [m["unmapped"]["payload"] for m in (opened, changed, closed)]
        assert [(p["ticket"], p["state"], p["stop_loss"]) for p in payloads] == [
            (ticket, "OPEN", None),
            (ticket, "OPEN", "90"),
            (ticket, "CLOSED", "90"),
        ]
        assert [m["metadata"]["sequence"] for m in (opened, changed, closed)] == [1, 2, 3]
        for message in (opened, changed, closed):
            assert message["metadata"]["event_code"] == "positions"
            assert_conforms(validator, message)


class TestClosingVolumeIsClaimed:
    def test_a_resting_close_claims_its_volume_from_the_next_close(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY", "2")
            resting = http.post(
                "/v1/orders",
                json=order("r-1", "SELL", "2", type="LIMIT", price="200", position_ticket=ticket),
            )
            second = http.post("/v1/orders", json=order("c-1", "SELL", "1", position_ticket=ticket))

        assert resting.json()["state"] == "ACKNOWLEDGED"
        assert second.json()["state"] == "REJECTED"
        assert "do not already close" in second.json()["reason"]

    def test_flatten_is_never_blocked_by_a_resting_close(self) -> None:
        app, _fake, _state = hedging_app()
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY", "2")
            http.post(
                "/v1/orders",
                json=order("r-1", "SELL", "2", type="LIMIT", price="200", position_ticket=ticket),
            )
            http.post("/v1/kill-switch", json={"action": "FLATTEN"})
            positions = http.get("/v1/positions").json()

        assert positions == []

    def test_a_resting_close_keeps_the_fresh_quote_rule_a_market_close_does_not_need(
        self,
    ) -> None:
        from mt5_bridge.core.limits_guard import LimitsConfig

        app, fake, _state = build_test_app(
            position_accounting=HEDGING,
            limits_config=LimitsConfig(
                symbol_allowlist=None,
                max_volume_per_order=Decimal(100),
                max_orders_per_minute=100,
                max_open_notional=Decimal(30),
                max_daily_loss=Decimal(10_000_000),
            ),
        )
        quote(fake)
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY", "1")
            resting = http.post(
                "/v1/orders",
                json=order("r-1", "SELL", "1", type="LIMIT", price="200", position_ticket=ticket),
            )

        # A point of WINZ25 is worth 0.20: the resting close (1 x 200 x 0.20 =
        # 40) is over the limit of 30; the opening order (1 x 105 x 0.20 = 21)
        # was not. A resting close keeps the rule.
        assert resting.json()["state"] == "REJECTED"
        assert "max_open_notional" in resting.json()["reason"]


class TestClosingUnderTheKillSwitchOnANettingAccount:
    def test_a_dead_man_latch_still_lets_the_client_close_its_position(self) -> None:
        """The demo of 2026-12-08: the lease expired while a position was open,
        the kill switch latched CANCEL_ALL, and every later close was refused."""
        clock = FixedClock(NOW_MS)
        app, fake, state = build_test_app(dead_man_timeout_seconds=1, clock=clock)
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/heartbeat")
            ticket = open_position(http, "o-1", "BUY", "2")
            clock.advance(5)
            asyncio.run(sweep_dead_man_once(state))
            closing = http.post(
                "/v1/orders", json=order("c-1", "SELL", "2", position_ticket=ticket)
            )
            reopening = http.post("/v1/orders", json=order("o-2", "BUY"))
            positions = http.get("/v1/positions").json()

        assert state.kill_switch.status().state.value == "CANCELED_ALL"
        assert closing.json()["state"] == "FILLED"
        assert reopening.json()["state"] == "REJECTED"
        assert positions == []


class TestTheLastCheckRunsWithTheSend:
    def test_a_netting_close_whose_position_closed_meanwhile_is_not_sent(self) -> None:
        app, fake, _state = build_test_app()
        quote(fake)
        original_check = fake.order_check
        sent: list[str] = []

        def check_then_close_elsewhere(intent: Any) -> Any:
            result = original_check(intent)
            if intent.side is OrderSide.SELL and intent.comment != "elsewhere" and not sent:
                # A stop-out, FLATTEN or another client closes the position
                # between the first check and the send.
                sent.append("elsewhere")
                fake.order_send(dataclasses.replace(intent, comment="elsewhere"))
            return result

        fake.order_check = check_then_close_elsewhere  # type: ignore[method-assign]
        with TypedTestClient(app) as http:
            ticket = open_position(http, "o-1", "BUY")
            closing = http.post("/v1/orders", json=order("c-1", "SELL", position_ticket=ticket))
            positions = http.get("/v1/positions").json()

        assert closing.json()["state"] == "REJECTED"
        assert "is not open" in closing.json()["reason"]
        assert positions == []  # flat, not reversed to a short

    def test_a_kill_switch_engaged_between_the_checks_and_the_send_stops_the_order(self) -> None:
        app, fake, state = build_test_app()
        quote(fake)
        original_check = fake.order_check

        def check_then_halt(intent: Any) -> Any:
            from mt5_bridge.core.kill_switch import KillSwitchAction

            state.kill_switch.activate(
                KillSwitchAction.HALT_NEW_ORDERS, reason="test", now=state.clock.now_utc()
            )
            return original_check(intent)

        fake.order_check = check_then_halt  # type: ignore[method-assign]
        with TypedTestClient(app) as http:
            response = http.post("/v1/orders", json=order("o-1", "BUY"))
            positions = http.get("/v1/positions").json()

        assert (response.json()["state"], response.json()["reason"]) == (
            "REJECTED",
            "kill switch engaged",
        )
        assert positions == []
