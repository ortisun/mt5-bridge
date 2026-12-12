"""Rearming the kill switch (plan §107): it needs a reason, kept as the
state's reason, and it is refused while any order is UNKNOWN."""

from decimal import Decimal

import pytest

from mt5_bridge.mt5.models import NewOrderIntent, OrderSendResult
from mt5_bridge.mt5.retcodes import Mt5RetCode

from testkit.app_builder import build_test_app
from testkit.fixtures import WINZ25
from testkit.http_client import TypedTestClient

HALT = {"action": "HALT_NEW_ORDERS", "reason": "drill"}


def timing_out(intent: NewOrderIntent) -> OrderSendResult:
    return OrderSendResult(
        retcode=Mt5RetCode.TIMEOUT,
        order=None,
        deal=None,
        volume=Decimal(0),
        price=Decimal(0),
        comment="timeout",
    )


def limit_order(client_order_id: str) -> dict[str, object]:
    return {
        "client_order_id": client_order_id,
        "symbol": WINZ25,
        "side": "BUY",
        "type": "LIMIT",
        "price": "100",
        "volume": "1",
        "time_in_force": "DAY",
    }


def test_a_rearm_keeps_its_reason() -> None:
    app, _fake, state = build_test_app()
    with TypedTestClient(app) as http:
        http.post("/v1/kill-switch", json=HALT)
        rearmed = http.delete("/v1/kill-switch", params={"reason": "drill over"}).json()

    assert (rearmed["state"], rearmed["reason"]) == ("NORMAL", "rearmed: drill over")
    assert state.audit.list_no_transaction()[-1].detail == "rearmed: drill over"


@pytest.mark.parametrize("params", [{}, {"reason": "   "}, {"reason": "x" * 501}])
def test_a_rearm_without_a_reason_is_invalid(params: dict[str, str]) -> None:
    app, _fake, state = build_test_app()
    with TypedTestClient(app) as http:
        http.post("/v1/kill-switch", json=HALT)
        refused = http.delete("/v1/kill-switch", params=params)

    assert refused.status_code == 422
    assert state.kill_switch.status().state.value == "HALTED"


def test_a_rearm_is_refused_while_an_order_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    app, fake, state = build_test_app()
    monkeypatch.setattr(fake, "order_send", timing_out)
    with TypedTestClient(app) as http:
        http.post("/v1/orders", json=limit_order("u-1"))
        http.post("/v1/kill-switch", json=HALT)
        refused = http.delete("/v1/kill-switch", params={"reason": "back to work"})

    assert refused.status_code == 409
    assert refused.json()["code"] == "RearmRefused"
    assert "u-1" in refused.json()["detail"]
    assert state.kill_switch.status().state.value == "HALTED"


def test_an_unknown_order_resolved_by_the_operator_lets_the_rearm_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plan §56: when reconciliation cannot decide an order, the operator
    settles it by hand, and only then may the kill switch be rearmed."""
    app, fake, state = build_test_app()
    monkeypatch.setattr(fake, "order_send", timing_out)
    with TypedTestClient(app) as http:
        http.post("/v1/orders", json=limit_order("u-1"))
        http.post("/v1/kill-switch", json=HALT)
        resolved = http.post(
            "/v1/orders/u-1/resolve",
            json={"state": "REJECTED", "reason": "no order or deal at the broker"},
        ).json()
        rearmed = http.delete("/v1/kill-switch", params={"reason": "u-1 settled"})

    assert (resolved["state"], resolved["reason"]) == (
        "REJECTED",
        "resolved by the operator: no order or deal at the broker",
    )
    assert rearmed.status_code == 200
    assert state.audit.list_no_transaction()[-2].path == "/v1/orders/u-1/resolve"


def test_only_an_unknown_order_can_be_resolved() -> None:
    app, fake, _state = build_test_app()
    with TypedTestClient(app) as http:
        http.post("/v1/orders", json=limit_order("l-1"))
        refused = http.post("/v1/orders/l-1/resolve", json={"state": "CANCELED", "reason": "x"})
        invalid = http.post("/v1/orders/l-1/resolve", json={"state": "UNKNOWN", "reason": "x"})

    assert (refused.status_code, refused.json()["code"]) == (409, "OrderStateConflict")
    assert invalid.status_code == 422
    assert fake.orders()
