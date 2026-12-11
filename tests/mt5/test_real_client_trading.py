"""``RealMt5Client`` trade requests and records against a scripted ``MetaTrader5``.

What the fake terminal cannot show, because it never passes through
``real_client.py``: the native request a STOP_LIMIT, a deviation, a GTD_DAY
validity or a position close becomes, and how the terminal's own records
(validity flags, stop-limit orders, protections, position ids) are read.
"""

import sys
import types
from collections.abc import Callable, Iterator
from decimal import Decimal
from itertools import count
from typing import Any

import pytest

from mt5_bridge.mt5.models import (
    FillingMode,
    ModifyOrderRequest,
    Mt5RetCode,
    NewOrderIntent,
    OrderSide,
    OrderType,
    TimeInForce,
)

# MQL5's SYMBOL_EXPIRATION_* values; the MetaTrader5 package does not export them.
SYMBOL_EXPIRATION_GTC = 1
SYMBOL_EXPIRATION_DAY = 2
SYMBOL_EXPIRATION_SPECIFIED = 4
SYMBOL_EXPIRATION_SPECIFIED_DAY = 8


class ScriptedMt5(types.ModuleType):
    def __init__(self) -> None:
        super().__init__("MetaTrader5")
        self._codes = count(1_000)
        self.sent: list[dict[str, object]] = []
        self.symbol: Any = None
        self.positions: tuple[Any, ...] = ()
        self.deals: tuple[Any, ...] = ()
        self.orders: tuple[Any, ...] = ()

    def __getattr__(self, name: str) -> int:
        if not name.isupper():
            raise AttributeError(name)
        code = next(self._codes)
        setattr(self, name, code)
        return code

    def order_send(self, request: dict[str, object]) -> Any:
        self.sent.append(request)
        return types.SimpleNamespace(
            retcode=10009, order=7, deal=0, volume=1.0, price=0.0, comment="done"
        )

    def order_check(self, request: dict[str, object]) -> Any:
        self.sent.append(request)
        return types.SimpleNamespace(
            retcode=0, comment="ok", balance=0.0, equity=0.0, margin=0.0, margin_free=0.0
        )

    def symbol_info(self, symbol: str) -> Any:
        return self.symbol

    def positions_get(self) -> tuple[Any, ...]:
        return self.positions

    def history_deals_get(self, date_from: int, date_to: int) -> tuple[Any, ...]:
        return self.deals

    def orders_get(self) -> tuple[Any, ...]:
        return self.orders

    def account_info(self) -> Any:
        return types.SimpleNamespace(
            login=1,
            balance=1000.0,
            equity=990.0,
            margin=10.0,
            margin_free=980.0,
            currency="BRL",
            margin_mode=self.ACCOUNT_MARGIN_MODE_RETAIL_NETTING,
            trade_allowed=True,
            server="Demo",
            trade_mode=self.ACCOUNT_TRADE_MODE_DEMO,
        )

    def last_error(self) -> tuple[int, str]:
        return (-1, "scripted")


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ScriptedMt5, Callable[[], Any]]]:
    scripted = ScriptedMt5()
    monkeypatch.setitem(sys.modules, "MetaTrader5", scripted)
    sys.modules.pop("mt5_bridge.mt5.real_client", None)

    def make_client() -> Any:
        from mt5_bridge.mt5.real_client import RealMt5Client

        return RealMt5Client()

    yield scripted, make_client
    sys.modules.pop("mt5_bridge.mt5.real_client", None)


def intent(**fields: Any) -> NewOrderIntent:
    values: dict[str, Any] = {
        "symbol": "WINZ26",
        "side": OrderSide.BUY,
        "order_type": OrderType.MARKET,
        "volume": Decimal(1),
        "time_in_force": TimeInForce.DAY,
        "filling_mode": FillingMode.RETURN,
        "magic": 9,
        "comment": "t",
    }
    values.update(fields)
    return NewOrderIntent(**values)


def symbol(expiration_mode: int, *, filling_mode: int = 0, trade_exemode: int = 0) -> Any:
    return types.SimpleNamespace(
        name="WINZ26",
        description="",
        currency_base="BRL",
        currency_profit="BRL",
        currency_margin="BRL",
        digits=0,
        trade_tick_size=5.0,
        trade_tick_value=1.0,
        volume_min=1.0,
        volume_max=100.0,
        volume_step=1.0,
        trade_contract_size=1.0,
        filling_mode=filling_mode,
        expiration_mode=expiration_mode,
        trade_exemode=trade_exemode,
        trade_mode=-1,
        visible=False,
    )


def test_a_stop_limit_order_sends_its_limit_price_as_stoplimit(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal

    make_client().order_send(
        intent(order_type=OrderType.STOP_LIMIT, price=Decimal(120), stop_limit_price=Decimal(125))
    )

    sent = scripted.sent[0]
    assert sent["type"] == scripted.ORDER_TYPE_BUY_STOP_LIMIT
    assert sent["action"] == scripted.TRADE_ACTION_PENDING
    assert (sent["price"], sent["stoplimit"]) == (120.0, 125.0)


def test_a_deviation_and_a_gtd_day_validity_reach_the_request(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal

    make_client().order_check(intent(deviation=15, time_in_force=TimeInForce.GTD_DAY, expiration=9))

    sent = scripted.sent[0]
    assert sent["deviation"] == 15
    assert sent["type_time"] == scripted.ORDER_TIME_SPECIFIED_DAY
    assert "stoplimit" not in sent


@pytest.mark.parametrize("time_in_force", [TimeInForce.IOC, TimeInForce.FOK])
def test_a_validity_with_no_order_time_is_refused_without_calling_the_terminal(
    terminal: tuple[ScriptedMt5, Callable[[], Any]], time_in_force: TimeInForce
) -> None:
    # IOC and FOK are MT5 filling modes; there is no ORDER_TIME_* for them.
    scripted, make_client = terminal
    client = make_client()

    checked = client.order_check(intent(time_in_force=time_in_force))
    sent = client.order_send(intent(time_in_force=time_in_force))

    assert scripted.sent == []
    assert checked.retcode is Mt5RetCode.INVALID
    assert (checked.balance, checked.margin_free) == (Decimal(1000), Decimal(980))
    assert sent.retcode is Mt5RetCode.INVALID
    assert sent.order is None
    assert time_in_force.value in sent.comment


def test_amending_a_stop_limit_order_sends_the_new_limit(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal

    make_client().modify_order(ModifyOrderRequest(ticket=7, stop_limit_price=Decimal(126)))

    assert scripted.sent[0]["stoplimit"] == 126.0


@pytest.mark.parametrize(
    ("flags", "modes"),
    [
        (SYMBOL_EXPIRATION_DAY, {TimeInForce.DAY}),
        (
            SYMBOL_EXPIRATION_GTC | SYMBOL_EXPIRATION_SPECIFIED | SYMBOL_EXPIRATION_SPECIFIED_DAY,
            {TimeInForce.GTC, TimeInForce.GTD, TimeInForce.GTD_DAY},
        ),
        (0, {TimeInForce.DAY}),
    ],
    ids=["day", "gtc-gtd-gtd_day", "none-declared"],
)
def test_a_symbol_accepts_the_validities_its_flags_declare(
    terminal: tuple[ScriptedMt5, Callable[[], Any]], flags: int, modes: set[TimeInForce]
) -> None:
    scripted, make_client = terminal
    scripted.symbol = symbol(flags)

    info = make_client().symbol_info("WINZ26")

    assert info is not None
    assert info.time_in_force_modes == modes


def test_a_symbol_accepts_the_filling_modes_its_flags_and_execution_declare(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    # SYMBOL_FILLING_FOK is 1 and SYMBOL_FILLING_IOC 2; RETURN has no flag
    # and is refused only under market execution. WINZ26 on the guest
    # reported flags 3 with exchange execution.
    scripted, make_client = terminal
    client = make_client()
    exchange = scripted.SYMBOL_TRADE_EXECUTION_EXCHANGE
    market = scripted.SYMBOL_TRADE_EXECUTION_MARKET
    cases = [
        (3, exchange, {FillingMode.FOK, FillingMode.IOC, FillingMode.RETURN}),
        (1, market, {FillingMode.FOK}),
        (2, market, {FillingMode.IOC}),
        (0, exchange, {FillingMode.RETURN}),
    ]
    for flags, execution, expected in cases:
        scripted.symbol = symbol(SYMBOL_EXPIRATION_DAY, filling_mode=flags, trade_exemode=execution)
        info = client.symbol_info("WINZ26")
        assert info is not None
        assert info.filling_modes == expected, (flags, execution)


def test_a_position_carries_its_protections_and_no_protection_is_none(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal
    common = {
        "symbol": "WINZ26",
        "type": scripted.POSITION_TYPE_BUY,
        "volume": 1.0,
        "price_open": 1.0,
        "price_current": 1.0,
        "swap": 0.0,
        "profit": 0.0,
        "time": 1,
        "magic": 9,
        "comment": "",
    }
    scripted.positions = (
        types.SimpleNamespace(ticket=1, sl=120.5, tp=0.0, **common),
        types.SimpleNamespace(ticket=2, sl=0.0, tp=0.0, **common),
    )

    first, second = make_client().positions()

    assert (first.stop_loss, first.take_profit) == (Decimal("120.5"), None)
    assert (second.stop_loss, second.take_profit) == (None, None)


def test_a_deal_and_an_order_name_their_position(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal
    scripted.deals = (
        types.SimpleNamespace(
            ticket=50,
            order=7,
            symbol="WINZ26",
            type=scripted.DEAL_TYPE_SELL,
            entry=scripted.DEAL_ENTRY_OUT,
            volume=1.0,
            price=1.0,
            commission=0.0,
            swap=0.0,
            profit=0.0,
            time_msc=1,
            magic=9,
            comment="",
            position_id=3,
        ),
    )
    scripted.orders = (
        types.SimpleNamespace(
            ticket=8,
            symbol="WINZ26",
            type=scripted.ORDER_TYPE_SELL_STOP_LIMIT,
            state=-1,
            volume_initial=1.0,
            volume_current=1.0,
            price_open=110.0,
            sl=0.0,
            tp=0.0,
            time_setup=1,
            time_expiration=0,
            magic=9,
            comment="",
            type_time=scripted.ORDER_TIME_DAY,
            type_filling=-1,
            price_stoplimit=105.0,
            position_id=0,
        ),
    )
    client = make_client()

    (deal,) = client.history_deals(0, 10)
    (order,) = client.orders()

    assert deal.position_ticket == 3
    assert (order.order_type, order.side) == (OrderType.STOP_LIMIT, OrderSide.SELL)
    assert (order.stop_limit_price, order.position_ticket) == (Decimal(105), None)


def test_a_closing_order_on_a_hedging_account_names_its_position(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal

    make_client().order_send(intent(side=OrderSide.SELL, position=42))

    assert scripted.sent[0]["position"] == 42


def test_a_close_by_is_its_own_trade_action_with_both_positions(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal

    make_client().order_send(
        intent(side=OrderSide.SELL, order_type=OrderType.CLOSE_BY, position=42, position_by=43)
    )

    assert scripted.sent[0] == {
        "action": scripted.TRADE_ACTION_CLOSE_BY,
        "position": 42,
        "position_by": 43,
        "magic": 9,
        "comment": "t",
    }


def test_protections_are_sent_together_and_none_is_zero(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    from mt5_bridge.mt5.models import ModifyPositionRequest

    scripted, make_client = terminal

    make_client().modify_position(
        ModifyPositionRequest(ticket=42, symbol="WINZ26", stop_loss=Decimal(120), take_profit=None)
    )

    assert scripted.sent[0] == {
        "action": scripted.TRADE_ACTION_SLTP,
        "position": 42,
        "symbol": "WINZ26",
        "sl": 120.0,
        "tp": 0.0,
    }


def test_close_by_orders_are_left_out_of_the_order_lists(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal
    scripted.orders = (
        types.SimpleNamespace(
            ticket=9,
            symbol="WINZ26",
            type=scripted.ORDER_TYPE_CLOSE_BY,
            state=-1,
            volume_initial=1.0,
            volume_current=0.0,
            price_open=0.0,
            sl=0.0,
            tp=0.0,
            time_setup=1,
            time_expiration=0,
            magic=9,
            comment="",
            type_time=scripted.ORDER_TIME_DAY,
            type_filling=-1,
            price_stoplimit=0.0,
            position_id=3,
        ),
    )

    assert make_client().orders() == ()


def test_a_strict_read_does_not_take_a_failure_for_nothing_open(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    from mt5_bridge.mt5.errors import Mt5ConnectionLost

    scripted, make_client = terminal
    scripted.positions = None  # type: ignore[assignment]
    client = make_client()

    assert client.positions() == ()
    with pytest.raises(Mt5ConnectionLost, match="positions_get"):
        client.positions(strict=True)


@pytest.mark.parametrize(
    ("error", "strict", "outcome"),
    [
        ((1, "Success"), True, "no deals"),
        ((-1, "Terminal: Call failed"), True, "raises"),
        ((-1, "Terminal: Call failed"), False, "no deals"),
    ],
)
def test_a_missing_deal_history_fails_only_a_strict_read_and_only_with_an_error(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
    monkeypatch: pytest.MonkeyPatch,
    error: tuple[int, str],
    strict: bool,
    outcome: str,
) -> None:
    """history_deals_get answers None on a failure; a None with RES_S_OK is
    read as an empty range, since the terminal's answer to one is unverified."""
    from mt5_bridge.mt5.errors import Mt5ConnectionLost

    scripted, make_client = terminal

    def no_answer(_from: int, _to: int) -> None:
        return None

    monkeypatch.setattr(scripted, "history_deals_get", no_answer)
    monkeypatch.setattr(scripted, "last_error", lambda: error)
    client = make_client()

    if outcome == "raises":
        with pytest.raises(Mt5ConnectionLost, match="history_deals_get failed"):
            client.history_deals(0, 10, strict=strict)
    else:
        assert client.history_deals(0, 10, strict=strict) == ()
