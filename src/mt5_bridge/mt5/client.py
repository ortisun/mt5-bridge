"""``Mt5Client``: the sole contract the bridge uses to speak to a terminal.

Every other module depends on this ``Protocol``, never on a concrete
implementation. ``fake_client.FakeMt5Client`` satisfies it deterministically
for every test; ``real_client.RealMt5Client`` (Windows-only) satisfies it by
calling the ``MetaTrader5`` package. Shaped around named intentions
(``order_send``, ``cancel_order``, ``modify_order``) rather than the real
library's single ``order_send(request_dict)`` entry point, so callers never
touch an untyped request dict; ``real_client.py`` is the one place that
builds MT5's native request shape from these typed intents.
"""

from decimal import Decimal
from typing import Protocol

from mt5_bridge.mt5.models import (
    AccountInfo,
    Bar,
    BookLevel,
    MarginEstimate,
    ModifyOrderRequest,
    ModifyPositionRequest,
    Mt5Credentials,
    Mt5Deal,
    Mt5ErrorInfo,
    Mt5Order,
    Mt5Position,
    NewOrderIntent,
    OrderCheckResult,
    OrderSendResult,
    OrderSide,
    ProfitEstimate,
    SymbolInfo,
    TerminalAttachment,
    TerminalInfo,
    Tick,
    TickKind,
    Timeframe,
)


class Mt5Client(Protocol):
    """Everything the bridge needs from a terminal. Nothing more.

    Methods mirror the real MetaTrader5 Python API's shape closely enough
    that ``real_client.py`` is a mechanical, low-risk translation, while
    staying strictly typed end to end (no raw dict request/response).
    """

    def connect(self, credentials: Mt5Credentials) -> None:
        """Establish the terminal session (``initialize`` + ``login``)."""
        ...

    def attach(self, attachment: TerminalAttachment) -> None:
        """Attach to the already logged-in terminal (``initialize`` without a login)."""
        ...

    def login(self, credentials: Mt5Credentials) -> None:
        """Log the running terminal in to another account (``login``),
        keeping the session. Raises ``Mt5ConnectionLost`` when the terminal
        refuses; the terminal is then on no known account."""
        ...

    def disconnect(self) -> None:
        """Tear down the terminal session (``shutdown``)."""
        ...

    def terminal_info(self) -> TerminalInfo: ...

    def account_info(self) -> AccountInfo: ...

    def symbols(self, group: str | None = None) -> tuple[SymbolInfo, ...]: ...

    def symbol_info(self, symbol: str) -> SymbolInfo | None: ...

    def symbol_tick(self, symbol: str) -> Tick | None: ...

    def copy_bars(
        self, symbol: str, timeframe: Timeframe, start_pos: int, count: int
    ) -> tuple[Bar, ...]:
        """Return up to ``count`` bars starting at ``start_pos`` bars back
        from the current one. ``start_pos=0`` is the still-forming bar;
        callers that only want closed bars pass ``start_pos>=1`` (plan
        rule 28) — and must still check ``Bar.is_closed`` themselves."""
        ...

    def copy_bars_range(
        self, symbol: str, timeframe: Timeframe, date_from_epoch: int, date_to_epoch: int
    ) -> tuple[Bar, ...]:
        """Every bar with ``date_from_epoch <= open time < date_to_epoch``,
        oldest first. The still-forming bar is included when the range reaches
        it; callers check ``Bar.is_closed`` (plan rule 28). The terminal bounds
        nothing here: the caller keeps the range small
        (``core/history_paging.py``)."""
        ...

    def copy_ticks(
        self, symbol: str, date_from_msc: int, count: int, kind: TickKind = TickKind.TRADE
    ) -> tuple[Tick, ...]:
        """Up to ``count`` ticks of ``kind`` from ``date_from_msc`` on, oldest
        first. The terminal takes the start in whole seconds: with a
        ``date_from_msc`` that is not a whole second, ticks of that second
        before it may be returned too."""
        ...

    def order_book(self, symbol: str) -> tuple[BookLevel, ...] | None:
        """The depth of ``symbol``. The first read subscribes the terminal to
        it (``market_book_add``); the subscription lasts until
        ``release_order_book``."""
        ...

    def release_order_book(self, symbol: str) -> None:
        """End the depth subscription of ``symbol`` (``market_book_release``).
        Releasing a symbol that is not subscribed does nothing."""
        ...

    def calc_margin(
        self, side: OrderSide, symbol: str, volume: Decimal, price: Decimal
    ) -> MarginEstimate:
        """``order_calc_margin``: the margin one order would need. Sends nothing."""
        ...

    def calc_profit(
        self,
        side: OrderSide,
        symbol: str,
        volume: Decimal,
        price_open: Decimal,
        price_close: Decimal,
    ) -> ProfitEstimate:
        """``order_calc_profit``: the profit of one trade between two prices."""
        ...

    def orders(self, *, strict: bool = False) -> tuple[Mt5Order, ...]:
        """The open orders. ``strict`` raises ``Mt5ConnectionLost`` when the
        terminal could not answer, instead of reading the failure as "none":
        for a caller that acts on "nothing is open"."""
        ...

    def positions(self, *, strict: bool = False) -> tuple[Mt5Position, ...]:
        """The open positions; ``strict`` as for ``orders``."""
        ...

    def history_orders(self, date_from_epoch: int, date_to_epoch: int) -> tuple[Mt5Order, ...]: ...

    def history_deals(
        self, date_from_epoch: int, date_to_epoch: int, *, strict: bool = False
    ) -> tuple[Mt5Deal, ...]:
        """The deals in a range; ``strict`` as for ``orders``."""
        ...

    def order_check(self, intent: NewOrderIntent) -> OrderCheckResult: ...

    def order_send(self, intent: NewOrderIntent) -> OrderSendResult: ...

    def modify_order(self, request: ModifyOrderRequest) -> OrderSendResult: ...

    def cancel_order(self, ticket: int) -> OrderSendResult: ...

    def modify_position(self, request: ModifyPositionRequest) -> OrderSendResult:
        """Replace the stop loss and take profit of an open position."""
        ...

    def last_error(self) -> Mt5ErrorInfo: ...
