"""STOP_LIMIT, deviation, GTD_DAY, the richer position and deal records, and
the symbol and position filters of the lists."""

import dataclasses
from decimal import Decimal

from mt5_bridge.core.limits_state_provider import compute_limits_state
from mt5_bridge.core.order_service import _hash_payload  # pyright: ignore[reportPrivateUsage]
from mt5_bridge.mt5.models import OrderSide, OrderType, TimeInForce

from testkit.app_builder import build_test_app
from testkit.contracts import assert_conforms, load_openapi, openapi_schema_validator
from testkit.fixtures import PETR4, WINZ25, dated_future_symbol
from testkit.http_client import TypedTestClient

OPENAPI = load_openapi()


def order_body(client_order_id: str, **fields: object) -> dict[str, object]:
    body: dict[str, object] = {
        "client_order_id": client_order_id,
        "symbol": WINZ25,
        "side": "BUY",
        "type": "MARKET",
        "volume": "1",
        "time_in_force": "DAY",
    }
    body.update(fields)
    return body


def quote(fake: object) -> None:
    fake.set_tick(  # type: ignore[attr-defined]
        WINZ25, bid=Decimal(100), ask=Decimal(105), last=Decimal(100), volume=Decimal(1)
    )


class TestStopLimit:
    def test_a_stop_limit_order_rests_with_its_limit_price(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            response = http.post(
                "/v1/orders",
                json=order_body("sl-1", type="STOP_LIMIT", price="120", stop_limit_price="125"),
            )

        body = response.json()
        assert response.status_code == 201
        assert (body["state"], body["price"], body["stop_limit_price"]) == (
            "ACKNOWLEDGED",
            "120",
            "125",
        )
        assert_conforms(openapi_schema_validator(OPENAPI, "Order"), body)

    def test_its_exposure_is_the_higher_of_stop_and_limit(self) -> None:
        app, _fake, state = build_test_app()
        with TypedTestClient(app) as http:
            http.post(
                "/v1/orders",
                json=order_body(
                    "sl-2", type="STOP_LIMIT", volume="2", price="120", stop_limit_price="125"
                ),
            )

        limits = compute_limits_state(
            journal=state.journal, equity_tracker=state.equity_tracker, clock=state.clock
        )
        # 2 contracts at the higher price, 125, a point of WINZ25 worth 0.20.
        assert limits.open_notional == Decimal(2) * Decimal(125) * Decimal("0.2")

    def test_without_a_limit_price_it_is_refused_before_it_is_journaled(self) -> None:
        app, _fake, state = build_test_app()
        with TypedTestClient(app) as http:
            response = http.post(
                "/v1/orders", json=order_body("sl-3", type="STOP_LIMIT", price="120")
            )

        assert response.status_code == 422
        assert response.json()["errors"] == [
            {"pointer": "#/stop_limit_price", "detail": "is required for a STOP_LIMIT order"}
        ]
        assert state.journal.get_no_transaction("sl-3") is None

    def test_a_limit_price_on_another_type_is_refused(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            response = http.post(
                "/v1/orders",
                json=order_body("sl-4", type="LIMIT", price="90", stop_limit_price="91"),
            )

        assert response.status_code == 422
        assert response.json()["errors"][0]["pointer"] == "#/stop_limit_price"

    def test_the_limit_price_can_be_amended_on_a_stop_limit_order_only(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            http.post(
                "/v1/orders",
                json=order_body("sl-5", type="STOP_LIMIT", price="120", stop_limit_price="125"),
            )
            http.post("/v1/orders", json=order_body("lim-5", type="LIMIT", price="90"))
            amended = http.patch("/v1/orders/sl-5", json={"stop_limit_price": "126"})
            refused = http.patch("/v1/orders/lim-5", json={"stop_limit_price": "91"})

        assert amended.status_code == 200
        assert refused.status_code == 422
        assert refused.json()["errors"][0]["pointer"] == "#/stop_limit_price"

    def test_a_repeat_with_the_same_limit_price_is_a_replay(self) -> None:
        app, _fake, _state = build_test_app()
        body = order_body("sl-6", type="STOP_LIMIT", price="120", stop_limit_price="125")
        with TypedTestClient(app) as http:
            first = http.post("/v1/orders", json=body)
            again = http.post("/v1/orders", json=body)
            other = http.post("/v1/orders", json={**body, "stop_limit_price": "130"})

        assert (first.status_code, again.status_code, other.status_code) == (201, 200, 409)


def test_a_request_without_the_new_fields_hashes_as_before_the_upgrade() -> None:
    """A retry sent across the upgrade must still be the same payload (plan §86)."""
    import hashlib
    import json

    parts = (
        WINZ25,
        OrderSide.BUY,
        OrderType.MARKET,
        Decimal(1),
        None,
        TimeInForce.DAY,
        None,
        None,
        None,
    )
    legacy = hashlib.sha256(json.dumps([str(p) for p in parts]).encode()).hexdigest()

    assert _hash_payload(*parts, stop_limit_price=None, deviation=None) == legacy
    assert _hash_payload(*parts, stop_limit_price=None, deviation=5) != legacy


class TestDeviationAndValidity:
    def test_deviation_is_accepted_on_a_market_order(self) -> None:
        app, fake, _state = build_test_app()
        quote(fake)
        with TypedTestClient(app) as http:
            response = http.post("/v1/orders", json=order_body("dv-1", deviation=10))

        assert response.json()["state"] == "FILLED"

    def test_deviation_on_a_resting_order_is_refused(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            response = http.post(
                "/v1/orders", json=order_body("dv-2", type="LIMIT", price="90", deviation=10)
            )

        assert response.status_code == 422
        assert response.json()["errors"] == [
            {"pointer": "#/deviation", "detail": "is allowed only on a MARKET order"}
        ]

    def test_a_check_applies_the_same_rules(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            response = http.post("/v1/orders/check", json=order_body("dv-3", deviation=-1))

        assert response.status_code == 422
        assert response.json()["errors"][0]["pointer"] == "#/deviation"

    def test_gtd_day_needs_an_expiration(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            response = http.post(
                "/v1/orders",
                json=order_body("gd-1", type="LIMIT", price="90", time_in_force="GTD_DAY"),
            )

        assert response.status_code == 422
        assert response.json()["errors"][0]["pointer"] == "#/expiration"

    def test_gtd_day_rests_where_the_symbol_declares_it(self) -> None:
        app, fake, _state = build_test_app()
        fake._symbols[WINZ25] = dataclasses.replace(  # pyright: ignore[reportPrivateUsage]
            dated_future_symbol(),
            time_in_force_modes=frozenset({TimeInForce.DAY, TimeInForce.GTD_DAY}),
        )
        with TypedTestClient(app) as http:
            response = http.post(
                "/v1/orders",
                json=order_body(
                    "gd-2",
                    type="LIMIT",
                    price="90",
                    time_in_force="GTD_DAY",
                    expiration=1_700_086_400,
                ),
            )

        assert response.json()["state"] == "ACKNOWLEDGED"
        assert response.json()["time_in_force"] == "GTD_DAY"


class TestPositionsAndHistory:
    def _trade(self, http: TypedTestClient, client_order_id: str, side: str, volume: str) -> None:
        response = http.post(
            "/v1/orders", json=order_body(client_order_id, side=side, volume=volume)
        )
        assert response.json()["state"] == "FILLED"

    def test_a_position_carries_its_ticket_protections_and_profit(self) -> None:
        app, fake, _state = build_test_app()
        quote(fake)
        with TypedTestClient(app) as http:
            response = http.post(
                "/v1/orders", json=order_body("pos-1", stop_loss="90", take_profit="130")
            )
            ticket = response.json()["ticket"]
            positions = http.get("/v1/positions").json()

        assert len(positions) == 1
        position = positions[0]
        assert (position["ticket"], position["stop_loss"], position["take_profit"]) == (
            ticket,
            "90",
            "130",
        )
        assert_conforms(openapi_schema_validator(OPENAPI, "Position"), position)

    def test_the_lists_filter_by_symbol(self) -> None:
        app, fake, _state = build_test_app()
        quote(fake)
        with TypedTestClient(app) as http:
            self._trade(http, "f-1", "BUY", "1")
            http.post("/v1/orders", json=order_body("f-2", type="LIMIT", price="90"))
            assert len(http.get("/v1/positions", params={"symbol": WINZ25}).json()) == 1
            assert http.get("/v1/positions", params={"symbol": PETR4}).json() == []
            assert len(http.get("/v1/orders", params={"symbol": WINZ25}).json()) == 1
            assert http.get("/v1/orders", params={"symbol": PETR4}).json() == []

    def test_deals_name_their_position_and_entry_and_filter_by_it(self) -> None:
        app, fake, state = build_test_app()
        quote(fake)
        now = int(state.clock.now_utc().timestamp())
        window = {"from_epoch": now - 60, "to_epoch": now + 60}
        with TypedTestClient(app) as http:
            self._trade(http, "d-1", "BUY", "2")
            position_ticket = http.get("/v1/positions").json()[0]["ticket"]
            self._trade(http, "d-2", "SELL", "2")
            deals = http.get("/v1/history/deals", params=window).json()
            of_position = http.get(
                "/v1/history/deals", params={**window, "position_ticket": position_ticket}
            ).json()
            of_other = http.get(
                "/v1/history/deals", params={**window, "position_ticket": position_ticket + 999}
            ).json()
            orders = http.get(
                "/v1/history/orders", params={**window, "position_ticket": position_ticket}
            ).json()

        assert [(d["entry"], d["position_ticket"]) for d in deals] == [
            ("IN", position_ticket),
            ("OUT", position_ticket),
        ]
        assert len(of_position) == 2
        assert of_other == []
        assert [o["position_ticket"] for o in orders] == [position_ticket, position_ticket]
        for deal in deals:
            assert_conforms(openapi_schema_validator(OPENAPI, "Deal"), deal)
        for order in orders:
            assert_conforms(openapi_schema_validator(OPENAPI, "HistoryOrder"), order)
