"""FLATTEN, the emergency path (plan §107): it cancels every working order
first, then closes every position, and only a disconnected terminal or an
account switch stops its orders. Each blocker below stopped it before (risk
audit probes P5 to P8, P12 and N5)."""

import dataclasses
from decimal import Decimal
from typing import Any

import pytest

from mt5_bridge.core.limits_guard import LimitsConfig
from mt5_bridge.core.position_limits import PositionLimits, RootLimit
from mt5_bridge.mt5.fake_client import FakeMt5Client
from mt5_bridge.mt5.models import PositionAccounting

from testkit.app_builder import build_test_app, permissive_limits_config
from testkit.contracts import assert_conforms, load_openapi, openapi_schema_validator
from testkit.fixtures import WINZ25
from testkit.http_client import TypedTestClient

OPENAPI = load_openapi()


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


def flatten(http: TypedTestClient) -> dict[str, Any]:
    response = http.post("/v1/kill-switch", json={"action": "FLATTEN"})
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


class TestFlattenReports:
    def test_it_cancels_working_orders_first_and_reports_flat(self) -> None:
        app, fake, _state = build_test_app()
        quote(fake)
        validator = openapi_schema_validator(OPENAPI, "KillSwitchActivation")
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY", "2"))
            resting = http.post(
                "/v1/orders", json=order("r-1", "BUY", type="LIMIT", price="90")
            ).json()
            body = flatten(http)
            resting_after = http.get("/v1/orders/r-1").json()

        assert_conforms(validator, body)
        assert body["state"] == "FLATTENED"
        assert body["canceled"] == [resting["ticket"]]
        assert body["cancel_failed"] == []
        assert [(o["side"], o["volume"], o["state"]) for o in body["closing_orders"]] == [
            ("SELL", "2", "FILLED")
        ]
        assert body["flat"] is True
        assert resting_after["state"] == "CANCELED"
        assert fake.orders() == () and fake.positions() == ()

    def test_halt_reports_no_effects(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            body = http.post("/v1/kill-switch", json={"action": "HALT_NEW_ORDERS"}).json()

        assert (body["canceled"], body["cancel_failed"], body["closing_orders"], body["flat"]) == (
            [],
            [],
            [],
            None,
        )

    def test_a_flatten_on_a_dropped_terminal_is_unavailable_and_still_latches(self) -> None:
        app, fake, state = build_test_app()
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY"))
            fake.simulate_disconnect()
            response = http.post("/v1/kill-switch", json={"action": "FLATTEN"})

        assert response.status_code == 503
        assert state.kill_switch.status().state.value == "FLATTENED"


class TestNothingButADisconnectBlocksFlatten:
    def test_not_the_order_rate(self) -> None:
        app, fake, _state = build_test_app(
            limits_config=dataclasses.replace(permissive_limits_config(), max_orders_per_minute=1)
        )
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY"))
            body = flatten(http)

        assert body["flat"] is True

    def test_not_the_volume_per_order(self) -> None:
        app, fake, _state = build_test_app(limits_config=permissive_limits_config())
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY", "5"))
            state = app.state.bridge
            state.order_service._limits_guard = type(state.order_service._limits_guard)(  # pyright: ignore[reportPrivateUsage]
                dataclasses.replace(permissive_limits_config(), max_volume_per_order=Decimal(1))
            )
            body = flatten(http)

        assert body["flat"] is True

    def test_not_the_allowlist(self) -> None:
        """A contract dropped from the allowlist after a roll must still close."""
        app, fake, _state = build_test_app()
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY"))
            state = app.state.bridge
            state.order_service._limits_guard = type(state.order_service._limits_guard)(  # pyright: ignore[reportPrivateUsage]
                LimitsConfig(
                    symbol_allowlist=frozenset({"PETR4"}),
                    max_volume_per_order=Decimal(1000),
                    max_orders_per_minute=1000,
                    max_open_notional=Decimal(10_000_000),
                    max_daily_loss=Decimal(10_000_000),
                )
            )
            body = flatten(http)

        assert body["flat"] is True

    def test_not_the_clock_drift(self) -> None:
        """The Mac-sleep incident of 2026-11-30: the guest clock 5,154 s behind
        refused every order."""
        app, fake, state = build_test_app()
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY"))
            state.clock_drift_state.drift_seconds = 5154.0
            refused = http.post("/v1/orders", json=order("o-2", "BUY"))
            body = flatten(http)

        assert refused.json()["state"] == "REJECTED"
        assert body["flat"] is True

    def test_not_an_unknown_order_on_the_symbol(self) -> None:
        app, fake, _state = build_test_app()
        quote(fake)
        original_send = fake.order_send
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY"))

            def lose(intent: Any) -> Any:
                from mt5_bridge.mt5.errors import Mt5ConnectionLost

                raise Mt5ConnectionLost("order_send returned None")

            fake.order_send = lose  # type: ignore[method-assign]
            lost = http.post("/v1/orders", json=order("o-2", "BUY")).json()
            fake.order_send = original_send  # type: ignore[method-assign]
            blocked = http.post("/v1/orders", json=order("o-3", "BUY")).json()
            body = flatten(http)

        assert lost["state"] == "UNKNOWN"
        assert blocked["state"] == "REJECTED"
        assert body["flat"] is True

    def test_not_an_unknown_point_value(self) -> None:
        app, fake, _state = build_test_app()
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY"))
            info = fake.symbol_info(WINZ25)
            assert info is not None
            fake._symbols[WINZ25] = dataclasses.replace(info, tick_value=Decimal(0))  # pyright: ignore[reportPrivateUsage]
            body = flatten(http)

        assert body["flat"] is True

    @pytest.mark.parametrize("accounting", list(PositionAccounting))
    def test_not_the_position_limit_on_either_account(self, accounting: PositionAccounting) -> None:
        app, fake, _state = build_test_app(
            position_accounting=accounting,
            position_limits=PositionLimits({"WIN": RootLimit(max_position=Decimal(1))}),
        )
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY"))
            body = flatten(http)

        assert body["flat"] is True

    def test_a_second_flatten_closes_what_is_still_open(self) -> None:
        app, fake, _state = build_test_app()
        quote(fake)
        with TypedTestClient(app) as http:
            http.post("/v1/orders", json=order("o-1", "BUY"))
            fake.simulate_disconnect()
            first = http.post("/v1/kill-switch", json={"action": "FLATTEN"})
            fake.simulate_reconnect()
            second = flatten(http)

        assert first.status_code == 503
        assert second["flat"] is True
        assert fake.positions() == ()
