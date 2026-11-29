"""The terminal's margin and profit calculators, shared by REST and gRPC.

Both transports validate the same way and report an unknown symbol as
``symbol-not-found``: the terminal answers ``None`` for one, which would
otherwise surface as ``terminal-unavailable``. A non-positive amount is an
``InvalidAmount``, which each transport reports as a validation problem
located its own way (a query parameter, a message field).
"""

from decimal import Decimal

from mt5_bridge.api.app_state import AppState
from mt5_bridge.api.errors import SYMBOL_NOT_FOUND, ProblemError
from mt5_bridge.api.run_on_worker import run_on_worker
from mt5_bridge.core.worker import CommandPriority
from mt5_bridge.mt5.models import MarginEstimate, OrderSide, ProfitEstimate


class InvalidAmount(ValueError):
    def __init__(self, field: str) -> None:
        self.field = field
        self.detail = "must be greater than zero"
        super().__init__(f"{field} {self.detail}")


def _require_positive(**amounts: Decimal) -> None:
    for field, value in amounts.items():
        if value <= 0:
            raise InvalidAmount(field)


async def _require_symbol(state: AppState, symbol: str) -> None:
    info = await run_on_worker(
        state.worker, CommandPriority.MARKET_POLL, lambda c: c.symbol_info(symbol)
    )
    if info is None:
        raise ProblemError(SYMBOL_NOT_FOUND, f"unknown symbol {symbol!r}")


async def estimate_margin(
    state: AppState, *, symbol: str, side: OrderSide, volume: Decimal, price: Decimal
) -> MarginEstimate:
    _require_positive(volume=volume, price=price)
    await _require_symbol(state, symbol)
    return await run_on_worker(
        state.worker,
        CommandPriority.MARKET_POLL,
        lambda c: c.calc_margin(side, symbol, volume, price),
    )


async def estimate_profit(
    state: AppState,
    *,
    symbol: str,
    side: OrderSide,
    volume: Decimal,
    price_open: Decimal,
    price_close: Decimal,
) -> ProfitEstimate:
    _require_positive(volume=volume, price_open=price_open, price_close=price_close)
    await _require_symbol(state, symbol)
    return await run_on_worker(
        state.worker,
        CommandPriority.MARKET_POLL,
        lambda c: c.calc_profit(side, symbol, volume, price_open, price_close),
    )
