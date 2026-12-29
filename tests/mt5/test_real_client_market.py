"""``RealMt5Client`` symbols, bars and ticks against a scripted ``MetaTrader5`` module.

The three behaviours below were seen on the demo guest in November 2026 and
cannot be reproduced by the fake terminal, which never passes through
``real_client.py``: ``symbols_get(None)`` answers ``False``, a bar range older
than the terminal's history answers with its oldest bar, and a tick carries
the side that took liquidity in its ``flags``.
"""

import sys
import types
from collections.abc import Callable, Iterator
from decimal import Decimal
from itertools import count
from typing import Any, NamedTuple

import pytest

from mt5_bridge.mt5.models import OrderSide, TickAggressor, TickKind, Timeframe

COPY_TICKS_ALL = 1
COPY_TICKS_INFO = 3
COPY_TICKS_TRADE = 2
TICK_FLAG_BID = 2
TICK_FLAG_ASK = 4
TICK_FLAG_LAST = 8
TICK_FLAG_VOLUME = 16
TICK_FLAG_BUY = 32
TICK_FLAG_SELL = 64
_TRADE = TICK_FLAG_LAST | TICK_FLAG_VOLUME


class LatestTick(NamedTuple):
    time: int
    time_msc: int
    bid: float
    ask: float
    last: float
    volume: float
    flags: int


class ScriptedMt5(types.ModuleType):
    def __init__(self) -> None:
        super().__init__("MetaTrader5")
        self._codes = count(1_000)
        self.COPY_TICKS_TRADE = COPY_TICKS_TRADE
        self.COPY_TICKS_INFO = COPY_TICKS_INFO
        self.COPY_TICKS_ALL = COPY_TICKS_ALL
        self.TICK_FLAG_BUY = TICK_FLAG_BUY
        self.TICK_FLAG_SELL = TICK_FLAG_SELL
        self.symbols_calls: list[tuple[Any, ...]] = []
        self.bars: list[dict[str, float]] = []
        self.ticks: list[dict[str, float]] = []
        self.tick_calls: list[tuple[str, int, int, int]] = []
        self.latest: LatestTick | None = None
        self.selected: list[str] = []
        self.margin_calls: list[tuple[int, str, float, float]] = []
        self.profit_calls: list[tuple[int, str, float, float, float]] = []
        self.margin: float | None = 1234.5
        self.profit: float | None = -12.25

    def __getattr__(self, name: str) -> int:
        if not name.isupper():
            raise AttributeError(name)
        code = next(self._codes)
        setattr(self, name, code)
        return code

    def symbols_get(self, *args: Any) -> tuple[Any, ...] | bool:
        self.symbols_calls.append(args)
        # What the terminal does with an explicit None: no tuple, a False.
        return False if args == (None,) else ()

    def copy_rates_range(
        self, symbol: str, timeframe: int, date_from: int, date_to: int
    ) -> list[dict[str, float]]:
        return self.bars

    def copy_ticks_from(
        self, symbol: str, date_from: int, count: int, flags: int
    ) -> list[dict[str, float]]:
        self.tick_calls.append((symbol, date_from, count, flags))
        return self.ticks

    def symbol_info_tick(self, symbol: str) -> LatestTick | None:
        return self.latest

    def symbol_select(self, symbol: str, enable: bool = True) -> bool:
        self.selected.append(symbol)
        return True

    def order_calc_margin(
        self, action: int, symbol: str, volume: float, price: float
    ) -> float | None:
        self.margin_calls.append((action, symbol, volume, price))
        return self.margin

    def order_calc_profit(
        self, action: int, symbol: str, volume: float, price_open: float, price_close: float
    ) -> float | None:
        self.profit_calls.append((action, symbol, volume, price_open, price_close))
        return self.profit

    def account_info(self) -> Any:
        return types.SimpleNamespace(
            login=1,
            balance=0.0,
            equity=0.0,
            margin=0.0,
            margin_free=0.0,
            currency="BRL",
            margin_mode=-1,
            trade_allowed=True,
            server="Demo",
            trade_mode=-1,
        )

    def last_error(self) -> tuple[int, str]:
        return (-1, "scripted failure")

    def version(self) -> tuple[int, int, str] | None:
        return (500, 4040, "21 Nov 2026")

    def terminal_info(self) -> Any:
        return types.SimpleNamespace(
            connected=True, trade_allowed=True, build=4040, name="MetaTrader 5", company="Broker"
        )

    def shutdown(self) -> None:
        return None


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


def _bar(time: int) -> dict[str, float]:
    return {
        "time": time,
        "open": 10.0,
        "high": 12.0,
        "low": 9.0,
        "close": 11.0,
        "tick_volume": 7.0,
        "real_volume": 25.0,
    }


def _tick(time_msc: int, flags: int) -> dict[str, float]:
    return {
        "time_msc": time_msc,
        "bid": 10.0,
        "ask": 10.5,
        "last": 10.5,
        "volume": 3.0,
        "flags": flags,
    }


def test_listing_every_symbol_asks_the_terminal_without_an_argument(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal

    assert make_client().symbols() == ()
    assert scripted.symbols_calls == [()]


def test_listing_a_group_passes_the_group_on(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal

    assert make_client().symbols("WIN*") == ()
    assert scripted.symbols_calls == [("WIN*",)]


def test_bar_reads_subscribe_before_requesting_history(
    terminal: tuple[ScriptedMt5, Callable[[], Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    scripted, make_client = terminal

    def rates(symbol: str, *_args: int) -> list[dict[str, float]]:
        assert symbol in scripted.selected
        return [_bar(1_000)]

    monkeypatch.setattr(scripted, "copy_rates_range", rates)
    monkeypatch.setattr(scripted, "copy_rates_from_pos", rates, raising=False)
    client = make_client()
    client.copy_bars_range("WDO$N", Timeframe.M1, 1_000, 2_000)
    client.copy_bars("WDOF27", Timeframe.M1, 1, 5)


def test_bars_the_terminal_returns_from_outside_the_range_are_left_out(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal
    # Asked for 1000..2000, the terminal adds its oldest bar, far later, and
    # one that opens exactly at the end of the range.
    scripted.bars = [_bar(1_000), _bar(1_940), _bar(2_000), _bar(9_000_000)]

    bars = make_client().copy_bars_range("WIN$N", Timeframe.M1, 1_000, 2_000)

    assert [bar.time for bar in bars] == [1_000, 1_940]


def test_a_bar_carries_the_tick_volume_and_the_exchange_volume(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal
    scripted.bars = [_bar(1_000)]

    (bar,) = make_client().copy_bars_range("WIN$N", Timeframe.M1, 1_000, 2_000)

    assert (bar.volume, bar.real_volume) == (Decimal(7), Decimal(25))


def test_trade_ticks_are_asked_for_and_carry_the_side_that_took_liquidity(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal
    scripted.ticks = [
        _tick(1_000, _TRADE | TICK_FLAG_BUY),
        _tick(1_001, _TRADE | TICK_FLAG_SELL),
        _tick(1_002, _TRADE | TICK_FLAG_BUY | TICK_FLAG_SELL),
        _tick(1_003, TICK_FLAG_BID | TICK_FLAG_ASK),
    ]

    ticks = make_client().copy_ticks("WINZ26", 5_000, 1_000)

    assert scripted.tick_calls == [("WINZ26", 5, 1_000, COPY_TICKS_TRADE)]
    assert [tick.aggressor for tick in ticks] == [
        TickAggressor.BUY,
        TickAggressor.SELL,
        TickAggressor.BOTH,
        None,
    ]
    assert ticks[0].last == Decimal("10.5")


def test_every_tick_carries_the_raw_flags_the_terminal_reports(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal
    scripted.ticks = [
        _tick(1_000, _TRADE | TICK_FLAG_BUY),
        _tick(1_001, TICK_FLAG_BID | TICK_FLAG_ASK),
        _tick(1_002, 0),
    ]
    scripted.latest = LatestTick(1, 1_000, 10.0, 10.5, 10.0, 2.0, TICK_FLAG_BID)

    ticks = make_client().copy_ticks("WINZ26", 5_000, 1_000)
    latest = make_client().symbol_tick("WINZ26")

    assert [tick.flags for tick in ticks] == [
        _TRADE | TICK_FLAG_BUY,
        TICK_FLAG_BID | TICK_FLAG_ASK,
        0,
    ]
    assert latest is not None
    assert latest.flags == TICK_FLAG_BID
    assert latest.aggressor is None


def test_the_latest_tick_carries_the_side_that_took_liquidity(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal
    scripted.latest = LatestTick(1, 1_000, 10.0, 10.5, 10.0, 2.0, _TRADE | TICK_FLAG_SELL)

    tick = make_client().symbol_tick("WINZ26")

    assert tick is not None
    assert tick.aggressor is TickAggressor.SELL


@pytest.mark.parametrize(
    ("kind", "flags"),
    [
        (TickKind.TRADE, COPY_TICKS_TRADE),
        (TickKind.INFO, COPY_TICKS_INFO),
        (TickKind.ALL, COPY_TICKS_ALL),
    ],
)
def test_each_tick_kind_asks_the_terminal_for_its_own_copy_flag(
    terminal: tuple[ScriptedMt5, Callable[[], Any]], kind: TickKind, flags: int
) -> None:
    scripted, make_client = terminal

    make_client().copy_ticks("WINZ26", 5_000, 10, kind)

    assert scripted.tick_calls == [("WINZ26", 5, 10, flags)]


def test_reading_the_latest_tick_puts_the_symbol_in_market_watch_once(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal
    client = make_client()

    client.symbol_tick("PETR4")
    client.symbol_tick("PETR4")

    assert scripted.selected == ["PETR4"]


def test_the_margin_calculator_answers_in_decimal_and_the_account_currency(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal

    estimate = make_client().calc_margin(OrderSide.SELL, "WINZ26", Decimal("2"), Decimal("130000"))

    assert (estimate.margin, estimate.currency) == (Decimal("1234.5"), "BRL")
    assert scripted.margin_calls == [(scripted.ORDER_TYPE_SELL, "WINZ26", 2.0, 130000.0)]


def test_the_profit_calculator_keeps_the_sign_of_a_loss(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal

    estimate = make_client().calc_profit(
        OrderSide.BUY, "WINZ26", Decimal("1"), Decimal("130000"), Decimal("129995")
    )

    assert estimate.profit == Decimal("-12.25")
    assert scripted.profit_calls == [(scripted.ORDER_TYPE_BUY, "WINZ26", 1.0, 130000.0, 129995.0)]


def test_a_calculator_the_terminal_cannot_answer_is_a_lost_connection(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    from mt5_bridge.mt5.errors import Mt5ConnectionLost

    scripted, make_client = terminal
    scripted.margin = None

    with pytest.raises(Mt5ConnectionLost, match="order_calc_margin"):
        make_client().calc_margin(OrderSide.BUY, "WINZ26", Decimal("1"), Decimal("1"))


def test_the_terminal_reports_its_version_and_build_date(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    _, make_client = terminal

    info = make_client().terminal_info()

    assert (info.version, info.build, info.build_date) == (500, 4040, "21 Nov 2026")
