"""Read a bar page for REST and gRPC, yielding the worker during terminal synchronization."""

import asyncio

from mt5_bridge.api.app_state import AppState
from mt5_bridge.api.errors import TERMINAL_UNAVAILABLE, ProblemError
from mt5_bridge.api.run_on_worker import run_on_worker
from mt5_bridge.core.history_paging import BarPagePlan, MinuteGap, live_minute_gap, read_bar_page
from mt5_bridge.core.worker import CommandPriority
from mt5_bridge.mt5.client import Mt5Client
from mt5_bridge.mt5.models import Bar, Timeframe

_RETRY_DELAYS = (0.1, 0.3, 0.6)


async def load_bar_page(
    state: AppState, symbol: str, timeframe: Timeframe, plan: BarPagePlan, page: int
) -> tuple[Bar, ...]:
    """Retry the whole page. Even its last apparently closed bar may still be partial."""
    start, end = plan.window(page)
    now = state.clock.now_ms() // 1000

    def read(client: Mt5Client) -> tuple[tuple[Bar, ...], MinuteGap | None]:
        bars = read_bar_page(client, symbol, timeframe, plan, page)
        gap = None
        if timeframe is Timeframe.M1:
            gap = live_minute_gap(client, symbol, bars, start, end, now)
        return bars, gap

    bars, gap = await run_on_worker(state.worker, CommandPriority.MARKET_POLL, read)
    if gap is None:
        return bars

    # Even tick history can be cold. Give a quiet page one more read. Preserve
    # evidence across attempts if the terminal then returns fewer bars or ticks.
    required: set[int] = set()
    for delay in _RETRY_DELAYS:
        required.update(bar.time for bar in bars)
        if gap is not None and gap.traded_open is not None:
            required.add(gap.traded_open)
        await asyncio.sleep(delay)
        bars, gap = await run_on_worker(state.worker, CommandPriority.MARKET_POLL, read)
        if (gap is None or gap.traded_open is None) and required.issubset(bar.time for bar in bars):
            return bars
    absent = (
        gap.traded_open
        if gap is not None and gap.traded_open is not None
        else min(required.difference(bar.time for bar in bars))
    )
    raise ProblemError(
        TERMINAL_UNAVAILABLE,
        f"{symbol} M1 history still missing a minute at {absent} UTC epoch seconds",
    )
