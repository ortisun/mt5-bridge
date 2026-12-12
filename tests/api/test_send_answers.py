"""The journal state an order_send answer leaves (plan §56): DONE_PARTIAL is
PARTIALLY_FILLED and still open; TIMEOUT is UNKNOWN and blocks the symbol
until reconciled, since it does not say whether the order reached the
trade server."""

from decimal import Decimal

import pytest

from mt5_bridge.core.limits_state_provider import compute_limits_state
from mt5_bridge.core.oms_state import BridgeOrderState
from mt5_bridge.core.order_service import _close_by_state, state_after_send  # pyright: ignore[reportPrivateUsage]
from mt5_bridge.mt5.models import NewOrderIntent, OrderSendResult
from mt5_bridge.mt5.retcodes import Mt5RetCode

from testkit.app_builder import build_test_app
from testkit.fixtures import WINZ25
from testkit.http_client import TypedTestClient


@pytest.mark.parametrize(
    ("retcode", "executes_now", "state"),
    [
        (Mt5RetCode.DONE, True, BridgeOrderState.FILLED),
        (Mt5RetCode.DONE, False, BridgeOrderState.ACKNOWLEDGED),
        (Mt5RetCode.PLACED, False, BridgeOrderState.ACKNOWLEDGED),
        (Mt5RetCode.DONE_PARTIAL, True, BridgeOrderState.PARTIALLY_FILLED),
        (Mt5RetCode.DONE_PARTIAL, False, BridgeOrderState.PARTIALLY_FILLED),
        (Mt5RetCode.TIMEOUT, True, BridgeOrderState.UNKNOWN),
        (Mt5RetCode.REJECT, True, BridgeOrderState.REJECTED),
        (Mt5RetCode.NO_MONEY, False, BridgeOrderState.REJECTED),
    ],
)
def test_each_answer_has_its_state(
    retcode: Mt5RetCode, executes_now: bool, state: BridgeOrderState
) -> None:
    assert state_after_send(retcode, executes_now=executes_now) is state


def answering(retcode: Mt5RetCode) -> object:
    def send(intent: NewOrderIntent) -> OrderSendResult:
        return OrderSendResult(
            retcode=retcode,
            order=42,
            deal=None,
            volume=intent.volume / 2,
            price=Decimal(0),
            comment=retcode.name.lower(),
        )

    return send


def limit_order(client_order_id: str, price: str = "100") -> dict[str, object]:
    return {
        "client_order_id": client_order_id,
        "symbol": WINZ25,
        "side": "BUY",
        "type": "LIMIT",
        "price": price,
        "volume": "2",
        "time_in_force": "DAY",
    }


def test_a_partial_fill_stays_open_and_counts_its_whole_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, fake, state = build_test_app()
    monkeypatch.setattr(fake, "order_send", answering(Mt5RetCode.DONE_PARTIAL))
    with TypedTestClient(app) as http:
        body = http.post("/v1/orders", json=limit_order("p-1")).json()

    assert (body["state"], body["mt5_retcode"]) == ("PARTIALLY_FILLED", 10010)
    limits = compute_limits_state(
        journal=state.journal, equity_tracker=state.equity_tracker, clock=state.clock
    )
    # Two contracts at 100, a point worth 0.20: 40, the whole order.
    assert limits.open_notional == Decimal("40.0")


def test_a_timeout_is_unknown_and_blocks_the_symbol(monkeypatch: pytest.MonkeyPatch) -> None:
    app, fake, _state = build_test_app()
    monkeypatch.setattr(fake, "order_send", answering(Mt5RetCode.TIMEOUT))
    with TypedTestClient(app) as http:
        timed_out = http.post("/v1/orders", json=limit_order("t-1")).json()
        monkeypatch.undo()
        blocked = http.post("/v1/orders", json=limit_order("t-2", price="95")).json()

    assert timed_out["state"] == "UNKNOWN"
    assert (blocked["state"], blocked["reason"]) == (
        "REJECTED",
        f"{WINZ25} has an unresolved UNKNOWN order; blocked until reconciled",
    )


@pytest.mark.parametrize(
    ("retcode", "state"),
    [
        (Mt5RetCode.DONE, BridgeOrderState.FILLED),
        (Mt5RetCode.DONE_PARTIAL, BridgeOrderState.FILLED),
        (Mt5RetCode.TIMEOUT, BridgeOrderState.UNKNOWN),
        (Mt5RetCode.REJECT, BridgeOrderState.REJECTED),
    ],
)
def test_a_close_by_never_stays_partly_filled(retcode: Mt5RetCode, state: BridgeOrderState) -> None:
    """A close-by is not in the terminal's order lists, so a row left
    PARTIALLY_FILLED would never close."""
    assert _close_by_state(retcode) is state
