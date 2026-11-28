"""``RealMt5Client`` symbols, bars and ticks against a scripted ``MetaTrader5`` module.

The behaviours below were seen on the demo guest in November 2026 and
cannot be reproduced by the fake terminal, which never passes through
``real_client.py``: ``symbols_get(None)`` answers ``False``, and a bar range older
than the terminal's history answers with its oldest bar.
"""

import sys
import types
from collections.abc import Callable, Iterator
from itertools import count
from typing import Any

import pytest

from mt5_bridge.mt5.models import Timeframe


class ScriptedMt5(types.ModuleType):
    def __init__(self) -> None:
        super().__init__("MetaTrader5")
        self._codes = count(1_000)
        self.symbols_calls: list[tuple[Any, ...]] = []
        self.bars: list[dict[str, float]] = []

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

    def symbol_info_tick(self, symbol: str) -> None:
        return None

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
    return {"time": time, "open": 10.0, "high": 12.0, "low": 9.0, "close": 11.0, "tick_volume": 7.0}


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


def test_bars_the_terminal_returns_from_outside_the_range_are_left_out(
    terminal: tuple[ScriptedMt5, Callable[[], Any]],
) -> None:
    scripted, make_client = terminal
    # Asked for 1000..2000, the terminal adds its oldest bar, far later, and
    # one that opens exactly at the end of the range.
    scripted.bars = [_bar(1_000), _bar(1_940), _bar(2_000), _bar(9_000_000)]

    bars = make_client().copy_bars_range("WIN$N", Timeframe.M1, 1_000, 2_000)

    assert [bar.time for bar in bars] == [1_000, 1_940]
