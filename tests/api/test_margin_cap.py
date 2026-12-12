"""MT5_BRIDGE_MAX_MARGIN_RATIO (plan §107): the margin in use, as the
terminal reports it, plus a new order's margin from the terminal's
calculator may not pass a share of the equity. The fake terminal's
calculator asks the full notional: one WINZ25 at 105 needs 105."""

from decimal import Decimal

import pytest
from fastapi import FastAPI

from mt5_bridge.core.limits_guard import LimitsConfig
from mt5_bridge.mt5.errors import Mt5ConnectionLost
from mt5_bridge.mt5.fake_client import FakeMt5Client
from mt5_bridge.mt5.models import MarginEstimate

from testkit.app_builder import build_test_app
from testkit.fixtures import WINZ25
from testkit.http_client import TypedTestClient


def limits(ratio: str | None) -> LimitsConfig:
    return LimitsConfig(
        symbol_allowlist=None,
        max_volume_per_order=Decimal(100),
        max_orders_per_minute=1000,
        max_open_notional=Decimal(10_000_000),
        max_daily_loss=Decimal(10_000_000),
        max_margin_ratio=None if ratio is None else Decimal(ratio),
    )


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


def desk(
    ratio: str | None, *, equity: str = "1000", margin: str = "0"
) -> tuple[FastAPI, FakeMt5Client]:
    app, fake, _state = build_test_app(limits_config=limits(ratio))
    fake.set_tick(WINZ25, bid=Decimal(100), ask=Decimal(105), last=Decimal(100), volume=Decimal(1))
    fake.set_equity(Decimal(equity))
    fake.set_margin(Decimal(margin))
    return app, fake


def test_an_order_within_the_ratio_fills() -> None:
    app, _fake = desk("0.5", margin="395")
    with TypedTestClient(app) as http:
        filled = http.post("/v1/orders", json=order("o-1")).json()

    # 395 in use + 105 for the order = 500 = 0.5 of 1000.
    assert filled["state"] == "FILLED"


def test_an_order_past_the_ratio_is_refused() -> None:
    app, fake = desk("0.5", margin="400")
    with TypedTestClient(app) as http:
        refused = http.post("/v1/orders", json=order("o-1")).json()

    assert (refused["state"], refused["reason"]) == (
        "REJECTED",
        "margin: 400 in use and 105 for this order exceed max_margin_ratio 0.5 of equity 1000",
    )
    assert fake.positions() == ()


def test_a_resting_order_is_asked_about_at_its_own_price() -> None:
    app, _fake = desk("0.5", margin="410")
    with TypedTestClient(app) as http:
        at_90 = http.post("/v1/orders", json=order("l-1", type="LIMIT", price="90")).json()
        at_95 = http.post("/v1/orders", json=order("l-2", type="LIMIT", price="95")).json()

    assert at_90["state"] == "ACKNOWLEDGED"
    assert at_95["state"] == "REJECTED"


def test_a_stop_limit_is_asked_about_at_its_higher_price() -> None:
    app, _fake = desk("0.5", margin="400")
    with TypedTestClient(app) as http:
        refused = http.post(
            "/v1/orders",
            json=order("s-1", type="STOP_LIMIT", price="90", stop_limit_price="101"),
        ).json()

    assert refused["state"] == "REJECTED"
    assert "101 for this order" in refused["reason"]


def test_a_close_of_a_named_position_is_not_held_to_the_ratio() -> None:
    app, fake = desk("0.5")
    with TypedTestClient(app) as http:
        http.post("/v1/orders", json=order("o-1"))
        (position,) = fake.positions()
        fake.set_margin(Decimal(900))
        close = http.post(
            "/v1/orders", json=order("c-1", side="SELL", position_ticket=position.ticket)
        ).json()

    assert close["state"] == "FILLED"
    assert fake.positions() == ()


def test_no_equity_refuses_every_order_that_adds_margin() -> None:
    app, _fake = desk("1", equity="0")
    with TypedTestClient(app) as http:
        refused = http.post("/v1/orders", json=order("o-1")).json()

    assert refused["state"] == "REJECTED"
    assert refused["reason"].startswith("margin:")


def test_a_calculator_that_cannot_answer_refuses_the_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, fake = desk("0.5")

    def lost(*_args: object) -> MarginEstimate:
        raise Mt5ConnectionLost("order_calc_margin failed")

    monkeypatch.setattr(fake, "calc_margin", lost)
    with TypedTestClient(app) as http:
        refused = http.post("/v1/orders", json=order("o-1")).json()

    assert (refused["state"], refused["reason"]) == (
        "REJECTED",
        "margin unreadable: terminal connection lost",
    )


def test_without_a_ratio_the_calculator_is_never_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    app, fake = desk(None, margin="100000")

    def unexpected(*_args: object) -> MarginEstimate:
        raise AssertionError("calc_margin called without a margin cap")

    monkeypatch.setattr(fake, "calc_margin", unexpected)
    with TypedTestClient(app) as http:
        filled = http.post("/v1/orders", json=order("o-1")).json()

    assert filled["state"] == "FILLED"
