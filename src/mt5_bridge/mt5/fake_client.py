"""A deterministic, in-memory terminal used by every test on macOS/Linux.

Implements ``Mt5Client`` well enough to exercise the bridge's real logic
(idempotent submission, cancel-replace races, closed-bar semantics, boot
reconciliation, disconnect handling) without a real terminal, a sleep, or the
network. Time only moves when the injected ``Clock`` moves; order/position
math is simplified where the simplification is documented and does not
affect the behaviors the bridge is responsible for (see ADR-025).
"""

import dataclasses
import itertools
from collections import deque
from collections.abc import Iterable
from decimal import Decimal

from mt5_bridge.clock import Clock, SystemClock
from mt5_bridge.mt5.errors import Mt5ConnectionLost
from mt5_bridge.mt5.models import (
    AccountInfo,
    Bar,
    BookLevel,
    DealEntry,
    MarginEstimate,
    ModifyOrderRequest,
    ModifyPositionRequest,
    Mt5Credentials,
    Mt5Deal,
    Mt5ErrorInfo,
    Mt5Order,
    Mt5OrderState,
    Mt5Position,
    Mt5RetCode,
    NewOrderIntent,
    OrderCheckResult,
    OrderSendResult,
    OrderSide,
    OrderType,
    PositionAccounting,
    ProfitEstimate,
    SymbolInfo,
    TerminalAttachment,
    TerminalInfo,
    Tick,
    TickAggressor,
    TickKind,
    Timeframe,
)

__all__ = ["FakeMt5Client", "Mt5ConnectionLost"]

_OrderOutcome = OrderSendResult | Exception


class FakeMt5Client:
    """Deterministic stand-in for a connected MT5 terminal.

    Test-control surface (not part of ``Mt5Client``): ``set_tick``,
    ``push_bar``, ``set_book``, ``force_fill``, ``simulate_disconnect``,
    ``simulate_reconnect``, ``queue_order_send_result``,
    ``queue_cancel_result``.
    """

    def __init__(
        self,
        *,
        symbols: Iterable[SymbolInfo],
        account: AccountInfo,
        clock: Clock | None = None,
    ) -> None:
        self._symbols: dict[str, SymbolInfo] = {symbol.name: symbol for symbol in symbols}
        self._account = account
        self._accounts: dict[int, tuple[AccountInfo, str]] = {}
        self._clock: Clock = clock or SystemClock()
        self._connected = False

        self._ticks: dict[str, Tick] = {}
        self._tick_history: dict[str, list[Tick]] = {}
        self._bars: dict[tuple[str, Timeframe], list[Bar]] = {}
        self._book: dict[str, tuple[BookLevel, ...] | None] = {}
        self.book_subscriptions: set[str] = set()
        """Symbols whose depth is subscribed, as ``market_book_add`` would
        leave them: read by tests that check a release happened."""
        self._quote_ticks: dict[str, list[Tick]] = {}

        self._orders: dict[int, Mt5Order] = {}
        self._closed_at: dict[int, int] = {}
        self._deals: dict[int, Mt5Deal] = {}
        # By position ticket. A netting account holds at most one per symbol;
        # a hedging account holds one per opening order.
        self._positions: dict[int, Mt5Position] = {}

        self._next_ticket = itertools.count(1000)
        self._next_deal = itertools.count(5000)
        self._last_error = Mt5ErrorInfo(code=0, description="no error")

        self._queued_order_send: deque[_OrderOutcome] = deque()
        self._queued_cancel: deque[_OrderOutcome] = deque()

    # ------------------------------------------------------------------
    # Mt5Client
    # ------------------------------------------------------------------

    def connect(self, credentials: Mt5Credentials) -> None:
        del credentials  # the fake never checks a password
        self._connected = True

    def login(self, credentials: Mt5Credentials) -> None:
        """Switch to an account registered with ``add_account``, checking its
        password and server as the trade server would."""
        self._ensure_connected()
        known = self._accounts.get(credentials.login)
        if (
            known is None
            or known[1] != credentials.password
            or (known[0].server != credentials.server)
        ):
            self._last_error = Mt5ErrorInfo(code=-6, description="Authorization failed")
            raise Mt5ConnectionLost("login failed: mt5_error=(-6, 'Authorization failed')")
        self._account = known[0]

    def add_account(self, account: AccountInfo, *, password: str) -> None:
        """Make ``account`` one ``login`` can switch to (test control)."""
        self._accounts[account.login] = (account, password)

    def attach(self, attachment: TerminalAttachment) -> None:
        del attachment  # the fake terminal is always "logged in"
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def terminal_info(self) -> TerminalInfo:
        return TerminalInfo(
            connected=self._connected,
            algo_trading_enabled=True,
            build=0,
            name="FakeTerminal",
            company="mt5-bridge",
        )

    def account_info(self) -> AccountInfo:
        self._ensure_connected()
        return self._account

    def symbols(self, group: str | None = None) -> tuple[SymbolInfo, ...]:
        self._ensure_connected()
        if group is None:
            return tuple(self._symbols.values())
        return tuple(s for s in self._symbols.values() if group in s.name)

    def symbol_info(self, symbol: str) -> SymbolInfo | None:
        self._ensure_connected()
        return self._symbols.get(symbol)

    def symbol_tick(self, symbol: str) -> Tick | None:
        self._ensure_connected()
        return self._ticks.get(symbol)

    def copy_bars(
        self, symbol: str, timeframe: Timeframe, start_pos: int, count: int
    ) -> tuple[Bar, ...]:
        self._ensure_connected()
        ordered = self._bars.get((symbol, timeframe), [])
        end = len(ordered) - start_pos
        if end <= 0:
            return ()
        begin = max(0, end - count)
        return tuple(ordered[begin:end])

    def copy_bars_range(
        self, symbol: str, timeframe: Timeframe, date_from_epoch: int, date_to_epoch: int
    ) -> tuple[Bar, ...]:
        self._ensure_connected()
        return tuple(
            bar
            for bar in self._bars.get((symbol, timeframe), [])
            if date_from_epoch <= bar.time < date_to_epoch
        )

    def copy_ticks(
        self, symbol: str, date_from_msc: int, count: int, kind: TickKind = TickKind.TRADE
    ) -> tuple[Tick, ...]:
        """``set_tick`` records trade ticks, ``push_quote_tick`` quote-only
        ones; ``ALL`` merges both in time order (trade first on a tie)."""
        self._ensure_connected()
        trades = self._tick_history.get(symbol, []) if kind is not TickKind.INFO else []
        quotes = self._quote_ticks.get(symbol, []) if kind is not TickKind.TRADE else []
        history = sorted([*trades, *quotes], key=lambda tick: tick.time_msc)
        matching = [tick for tick in history if tick.time_msc >= date_from_msc]
        return tuple(matching[:count])

    def order_book(self, symbol: str) -> tuple[BookLevel, ...] | None:
        self._ensure_connected()
        self.book_subscriptions.add(symbol)
        return self._book.get(symbol)

    def release_order_book(self, symbol: str) -> None:
        self._ensure_connected()
        self.book_subscriptions.discard(symbol)

    def calc_margin(
        self, side: OrderSide, symbol: str, volume: Decimal, price: Decimal
    ) -> MarginEstimate:
        """Simplified (ADR-025): the full notional, ``volume * contract_size *
        price``, for either side; no leverage or exchange margin table."""
        del side
        self._ensure_connected()
        info = self._require_symbol(symbol)
        return MarginEstimate(
            margin=volume * info.contract_size * price, currency=self._account.currency
        )

    def calc_profit(
        self,
        side: OrderSide,
        symbol: str,
        volume: Decimal,
        price_open: Decimal,
        price_close: Decimal,
    ) -> ProfitEstimate:
        """Tick arithmetic, as MetaTrader computes futures profit: the price
        move in ticks times ``tick_value`` per lot."""
        self._ensure_connected()
        info = self._require_symbol(symbol)
        move = price_close - price_open if side is OrderSide.BUY else price_open - price_close
        return ProfitEstimate(
            profit=move / info.tick_size * info.tick_value * volume,
            currency=self._account.currency,
        )

    def orders(self, *, strict: bool = False) -> tuple[Mt5Order, ...]:
        """``strict`` changes nothing here: the fake answers or, when
        disconnected, raises either way."""
        del strict
        self._ensure_connected()
        return tuple(o for ticket, o in self._orders.items() if ticket not in self._closed_at)

    def positions(self, *, strict: bool = False) -> tuple[Mt5Position, ...]:
        del strict
        self._ensure_connected()
        return tuple(self._positions.values())

    def history_orders(self, date_from_epoch: int, date_to_epoch: int) -> tuple[Mt5Order, ...]:
        self._ensure_connected()
        result: list[Mt5Order] = []
        for ticket, order in self._orders.items():
            if order.order_type is OrderType.CLOSE_BY:
                # As the real terminal client: close-by orders are left out
                # of the order lists; their OUT_BY deals stay in the history.
                continue
            if ticket not in self._closed_at:
                continue  # as the real terminal: only finished orders are history
            end_time = self._closed_at[ticket]
            if order.time_setup > date_to_epoch or end_time < date_from_epoch:
                continue
            result.append(order)
        return tuple(result)

    def history_deals(
        self, date_from_epoch: int, date_to_epoch: int, *, strict: bool = False
    ) -> tuple[Mt5Deal, ...]:
        del strict  # the fake raises whenever it is disconnected
        self._ensure_connected()
        lo, hi = date_from_epoch * 1000, date_to_epoch * 1000
        return tuple(d for d in self._deals.values() if lo <= d.time_msc <= hi)

    def order_check(self, intent: NewOrderIntent) -> OrderCheckResult:
        self._ensure_connected()
        retcode, reason = self._validate(intent)
        return OrderCheckResult(
            retcode=retcode,
            comment=reason,
            balance=self._account.balance,
            equity=self._account.equity,
            margin=self._account.margin,
            margin_free=self._account.margin_free,
        )

    def order_send(self, intent: NewOrderIntent) -> OrderSendResult:
        self._ensure_connected()
        if self._queued_order_send:
            return self._pop_queued(self._queued_order_send)

        retcode, reason = self._validate(intent)
        if retcode not in (Mt5RetCode.DONE, Mt5RetCode.PLACED):
            self._last_error = Mt5ErrorInfo(code=int(retcode), description=reason)
            return OrderSendResult(
                retcode=retcode,
                order=None,
                deal=None,
                volume=intent.volume,
                price=intent.price or Decimal(0),
                comment=reason,
            )

        ticket = next(self._next_ticket)
        now = self._clock.now_ms() // 1000

        if intent.order_type is OrderType.CLOSE_BY:
            return self._close_by(intent, ticket, now)

        if intent.order_type is OrderType.MARKET:
            tick = self._ticks.get(intent.symbol)
            fallback = intent.price or Decimal(0)
            fill_price = (
                (tick.ask if intent.side is OrderSide.BUY else tick.bid) if tick else fallback
            )
            order = Mt5Order(
                ticket=ticket,
                symbol=intent.symbol,
                side=intent.side,
                order_type=intent.order_type,
                state=Mt5OrderState.FILLED,
                volume_initial=intent.volume,
                volume_current=Decimal(0),
                price_open=fill_price,
                stop_loss=intent.stop_loss,
                take_profit=intent.take_profit,
                time_setup=now,
                time_expiration=intent.expiration,
                magic=intent.magic,
                comment=intent.comment,
                time_in_force=intent.time_in_force,
                filling_mode=intent.filling_mode,
                position_ticket=intent.position,
            )
            self._orders[ticket] = order
            self._closed_at[ticket] = now
            deal_ticket = self._fill(order, fill_price, intent.volume)
            return OrderSendResult(
                retcode=Mt5RetCode.DONE,
                order=ticket,
                deal=deal_ticket,
                volume=intent.volume,
                price=fill_price,
                comment="filled",
            )

        order = Mt5Order(
            ticket=ticket,
            symbol=intent.symbol,
            side=intent.side,
            order_type=intent.order_type,
            state=Mt5OrderState.PLACED,
            volume_initial=intent.volume,
            volume_current=intent.volume,
            price_open=intent.price or Decimal(0),
            stop_loss=intent.stop_loss,
            take_profit=intent.take_profit,
            time_setup=now,
            time_expiration=intent.expiration,
            magic=intent.magic,
            comment=intent.comment,
            time_in_force=intent.time_in_force,
            filling_mode=intent.filling_mode,
            stop_limit_price=intent.stop_limit_price,
            position_ticket=intent.position,
        )
        self._orders[ticket] = order
        return OrderSendResult(
            retcode=Mt5RetCode.PLACED,
            order=ticket,
            deal=None,
            volume=intent.volume,
            price=order.price_open,
            comment="placed",
        )

    def modify_order(self, request: ModifyOrderRequest) -> OrderSendResult:
        self._ensure_connected()
        order = self._orders.get(request.ticket)
        if order is None or request.ticket in self._closed_at:
            return OrderSendResult(
                retcode=Mt5RetCode.INVALID,
                order=request.ticket if order is not None else None,
                deal=None,
                volume=Decimal(0),
                price=Decimal(0),
                comment="order not open",
            )
        updated = dataclasses.replace(
            order,
            stop_limit_price=(
                request.stop_limit_price
                if request.stop_limit_price is not None
                else order.stop_limit_price
            ),
            price_open=request.price if request.price is not None else order.price_open,
            stop_loss=request.stop_loss if request.stop_loss is not None else order.stop_loss,
            take_profit=(
                request.take_profit if request.take_profit is not None else order.take_profit
            ),
            time_expiration=(
                request.expiration if request.expiration is not None else order.time_expiration
            ),
        )
        self._orders[request.ticket] = updated
        return OrderSendResult(
            retcode=Mt5RetCode.DONE,
            order=request.ticket,
            deal=None,
            volume=updated.volume_current,
            price=updated.price_open,
            comment="modified",
        )

    def cancel_order(self, ticket: int) -> OrderSendResult:
        self._ensure_connected()
        if self._queued_cancel:
            return self._pop_queued(self._queued_cancel)

        order = self._orders.get(ticket)
        if order is None:
            return OrderSendResult(
                retcode=Mt5RetCode.INVALID,
                order=None,
                deal=None,
                volume=Decimal(0),
                price=Decimal(0),
                comment="unknown ticket",
            )
        if ticket in self._closed_at:
            if order.state is Mt5OrderState.CANCELED:
                return OrderSendResult(
                    retcode=Mt5RetCode.DONE,
                    order=ticket,
                    deal=None,
                    volume=Decimal(0),
                    price=order.price_open,
                    comment="already canceled",
                )
            return OrderSendResult(
                retcode=Mt5RetCode.REJECT,
                order=ticket,
                deal=None,
                volume=Decimal(0),
                price=order.price_open,
                comment="order already finalized",
            )

        now = self._clock.now_ms() // 1000
        # The history order keeps whatever remained unfilled at the moment
        # of cancellation (never forced to zero), but the result itself
        # carries no dealt volume — exactly like the terminal's
        # TRADE_ACTION_REMOVE result (075 demo evidence). Anything filled
        # before the cancel is only visible in the deals.
        canceled = dataclasses.replace(order, state=Mt5OrderState.CANCELED)
        self._orders[ticket] = canceled
        self._closed_at[ticket] = now
        return OrderSendResult(
            retcode=Mt5RetCode.DONE,
            order=ticket,
            deal=None,
            volume=Decimal(0),
            price=order.price_open,
            comment="canceled",
        )

    def modify_position(self, request: ModifyPositionRequest) -> OrderSendResult:
        self._ensure_connected()
        position = self._positions.get(request.ticket)
        if position is None or position.symbol != request.symbol:
            return OrderSendResult(
                retcode=Mt5RetCode.INVALID,
                order=None,
                deal=None,
                volume=Decimal(0),
                price=Decimal(0),
                comment="position not found",
            )
        self._positions[request.ticket] = dataclasses.replace(
            position, stop_loss=request.stop_loss, take_profit=request.take_profit
        )
        return OrderSendResult(
            retcode=Mt5RetCode.DONE,
            order=None,
            deal=None,
            volume=position.volume,
            price=position.price_current,
            comment="protections set",
        )

    def last_error(self) -> Mt5ErrorInfo:
        return self._last_error

    # ------------------------------------------------------------------
    # Test-control surface
    # ------------------------------------------------------------------

    def set_equity(self, equity: Decimal) -> None:
        """Move the account's equity, as profit and loss would."""
        self._account = dataclasses.replace(self._account, equity=equity)

    def set_margin(self, margin: Decimal) -> None:
        """The margin the broker holds for the open positions and orders."""
        self._account = dataclasses.replace(self._account, margin=margin)

    def simulate_disconnect(self) -> None:
        """Model the terminal dropping out from under the bridge."""
        self._connected = False

    def simulate_reconnect(self) -> None:
        self._connected = True

    def set_tick(
        self,
        symbol: str,
        *,
        bid: Decimal,
        ask: Decimal,
        last: Decimal,
        volume: Decimal,
        aggressor: TickAggressor | None = None,
        flags: int | None = None,
    ) -> None:
        tick = Tick(
            symbol=symbol,
            time_msc=self._clock.now_ms(),
            bid=bid,
            ask=ask,
            last=last,
            volume=volume,
            aggressor=aggressor,
            flags=flags,
        )
        self._ticks[symbol] = tick
        self._tick_history.setdefault(symbol, []).append(tick)

    def push_quote_tick(
        self, symbol: str, *, bid: Decimal, ask: Decimal, flags: int | None = None
    ) -> None:
        """Record a change of the best bid or ask without a deal: a tick
        ``copy_ticks`` returns for ``INFO`` and ``ALL``, never for ``TRADE``."""
        last = self._ticks.get(symbol)
        tick = Tick(
            symbol=symbol,
            time_msc=self._clock.now_ms(),
            bid=bid,
            ask=ask,
            last=last.last if last is not None else Decimal(0),
            volume=Decimal(0),
            flags=flags,
        )
        self._ticks[symbol] = tick
        self._quote_ticks.setdefault(symbol, []).append(tick)

    def set_book(self, symbol: str, levels: tuple[BookLevel, ...] | None) -> None:
        self._book[symbol] = levels

    def push_bar(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        time: int,
        o: Decimal | int,
        h: Decimal | int,
        low: Decimal | int,
        c: Decimal | int,
        volume: Decimal | int,
        real_volume: Decimal | int = 0,
    ) -> None:
        """Close the current forming bar (if any) and open a new one."""
        key = (symbol, timeframe)
        series = self._bars.setdefault(key, [])
        if series and not series[-1].is_closed:
            series[-1] = dataclasses.replace(series[-1], is_closed=True)
        series.append(
            Bar(
                symbol=symbol,
                timeframe=timeframe,
                time=time,
                open=Decimal(o),
                high=Decimal(h),
                low=Decimal(low),
                close=Decimal(c),
                volume=Decimal(volume),
                real_volume=Decimal(real_volume),
                is_closed=False,
            )
        )

    def partial_fill(
        self, ticket: int, filled_volume: Decimal, price: Decimal | None = None
    ) -> None:
        """Fill part of a resting order, leaving the remainder open — models
        a partial fill landing before (or racing) a cancel/replace request,
        so cancel-replace remainder math has something real to compute
        against (plan §114/§56)."""
        order = self._orders[ticket]
        if filled_volume <= 0 or filled_volume > order.volume_current:
            raise ValueError(
                "filled_volume must be positive and at most the order's volume_current"
            )
        fill_price = price if price is not None else order.price_open
        updated = dataclasses.replace(
            order,
            state=Mt5OrderState.PARTIAL,
            volume_current=order.volume_current - filled_volume,
        )
        self._orders[ticket] = updated
        self._fill(updated, fill_price, filled_volume)

    def finish_as_reported(self, ticket: int) -> None:
        """Move an order to the history keeping the state it has, as a
        terminal that reports a finished, partly filled IOC order with
        ``ORDER_STATE_PARTIAL`` would (not yet seen on the Rico demo
        terminal; the bridge reads such an order as over either way)."""
        self._closed_at[ticket] = self._clock.now_ms() // 1000

    def force_fill(self, ticket: int, price: Decimal | None = None) -> None:
        """Fill a resting order out of band, modeling a concurrent fill that
        races a cancel/replace request already in flight."""
        order = self._orders[ticket]
        fill_price = price if price is not None else order.price_open
        filled = dataclasses.replace(order, state=Mt5OrderState.FILLED, volume_current=Decimal(0))
        self._orders[ticket] = filled
        now = self._clock.now_ms() // 1000
        self._closed_at[ticket] = now
        self._fill(filled, fill_price, order.volume_current)

    def queue_order_send_result(self, outcome: _OrderOutcome) -> None:
        self._queued_order_send.append(outcome)

    def queue_cancel_result(self, outcome: _OrderOutcome) -> None:
        self._queued_cancel.append(outcome)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _ensure_connected(self) -> None:
        if not self._connected:
            raise Mt5ConnectionLost("terminal is not connected")

    def _require_symbol(self, symbol: str) -> SymbolInfo:
        """The terminal answers ``None`` for an unknown symbol, which the real
        client reports as ``Mt5ConnectionLost`` with the terminal's error; a
        caller checks ``symbol_info`` first to tell the two apart."""
        info = self._symbols.get(symbol)
        if info is None:
            self._last_error = Mt5ErrorInfo(code=-1, description="unknown symbol")
            raise Mt5ConnectionLost(f"unknown symbol {symbol!r}")
        return info

    @staticmethod
    def _pop_queued(queue: deque[_OrderOutcome]) -> OrderSendResult:
        outcome = queue.popleft()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def _hedging(self) -> bool:
        return self._account.position_accounting is PositionAccounting.HEDGING

    def _validate(self, intent: NewOrderIntent) -> tuple[Mt5RetCode, str]:
        symbol = self._symbols.get(intent.symbol)
        if symbol is None:
            return Mt5RetCode.INVALID, "unknown symbol"
        if intent.order_type is OrderType.CLOSE_BY:
            return self._validate_close_by(intent)
        if intent.position is not None:
            position = self._positions.get(intent.position)
            if position is None or position.symbol != intent.symbol:
                return Mt5RetCode.INVALID, "position not found"
            if self._hedging() and (
                position.side is intent.side or intent.volume > position.volume
            ):
                return Mt5RetCode.INVALID_VOLUME, "the order does not close the position"
        if symbol.is_continuous_series:
            return (
                Mt5RetCode.INVALID,
                "continuous series symbols are not tradable; use the dated contract",
            )
        if intent.volume < symbol.volume_min or intent.volume > symbol.volume_max:
            return Mt5RetCode.INVALID_VOLUME, "volume outside the symbol's [min, max]"
        if (intent.volume % symbol.volume_step) != 0:
            return Mt5RetCode.INVALID_VOLUME, "volume is not a multiple of the volume step"
        if intent.filling_mode not in symbol.filling_modes:
            return Mt5RetCode.INVALID_FILL, "filling mode not supported for this symbol"
        if intent.time_in_force not in symbol.time_in_force_modes:
            return Mt5RetCode.INVALID, "time in force not supported for this symbol"
        if intent.order_type is not OrderType.MARKET and intent.price is None:
            return Mt5RetCode.INVALID_PRICE, "price is required for non-market orders"
        if intent.order_type is OrderType.STOP_LIMIT and intent.stop_limit_price is None:
            return Mt5RetCode.INVALID_PRICE, "stoplimit is required for a stop-limit order"
        if intent.order_type is OrderType.MARKET:
            return Mt5RetCode.DONE, "ok"
        return Mt5RetCode.PLACED, "ok"

    def _validate_close_by(self, intent: NewOrderIntent) -> tuple[Mt5RetCode, str]:
        if not self._hedging():
            return Mt5RetCode.INVALID, "close by is a hedging account operation"
        first = self._positions.get(intent.position) if intent.position else None
        second = self._positions.get(intent.position_by) if intent.position_by else None
        if first is None or second is None:
            return Mt5RetCode.INVALID, "position not found"
        if first.symbol != second.symbol or first.side is second.side:
            return Mt5RetCode.INVALID, "the positions are not opposite positions of one symbol"
        return Mt5RetCode.DONE, "ok"

    def _close_by(self, intent: NewOrderIntent, ticket: int, now: int) -> OrderSendResult:
        """Close ``position`` against ``position_by`` for the smaller of their
        volumes: one OUT_BY deal for each, at each position's open price
        (no market price is involved)."""
        first = self._positions[intent.position or 0]
        second = self._positions[intent.position_by or 0]
        volume = min(first.volume, second.volume)
        order = Mt5Order(
            ticket=ticket,
            symbol=intent.symbol,
            side=intent.side,
            order_type=OrderType.CLOSE_BY,
            state=Mt5OrderState.FILLED,
            volume_initial=volume,
            volume_current=Decimal(0),
            price_open=first.price_open,
            stop_loss=None,
            take_profit=None,
            time_setup=now,
            time_expiration=None,
            magic=intent.magic,
            comment=intent.comment,
            time_in_force=intent.time_in_force,
            filling_mode=intent.filling_mode,
            position_ticket=first.ticket,
        )
        self._orders[ticket] = order
        self._closed_at[ticket] = now
        deal_ticket = 0
        for position in (first, second):
            closing = dataclasses.replace(
                order,
                side=OrderSide.SELL if position.side is OrderSide.BUY else OrderSide.BUY,
            )
            deal_ticket = self._record_deal(
                closing, position.price_open, volume, DealEntry.OUT_BY, position.ticket
            )
            remaining = position.volume - volume
            if remaining == 0:
                del self._positions[position.ticket]
            else:
                self._positions[position.ticket] = dataclasses.replace(position, volume=remaining)
        return OrderSendResult(
            retcode=Mt5RetCode.DONE,
            order=ticket,
            deal=deal_ticket,
            volume=volume,
            price=first.price_open,
            comment="closed by",
        )

    def _target_position(self, order: Mt5Order) -> Mt5Position | None:
        """The position a fill of ``order`` lands on: on a netting account the
        symbol's one position; on a hedging account the one the order names
        (the position it closes, or the one its earlier fills opened)."""
        if self._hedging():
            if order.position_ticket is None:
                return None
            return self._positions.get(order.position_ticket)
        return next((p for p in self._positions.values() if p.symbol == order.symbol), None)

    def _fill(self, order: Mt5Order, price: Decimal, volume: Decimal) -> int:
        """Book one deal of ``order`` and apply it to the position. The order
        and the deal both name the position, as the terminal's
        ``position_id`` does."""
        entry, position_ticket = self._deal_entry(order, volume)
        deal_ticket = self._record_deal(order, price, volume, entry, position_ticket)
        self._apply_position(order, price, volume)
        current = self._orders.get(order.ticket)
        if current is not None and current.position_ticket is None:
            self._orders[order.ticket] = dataclasses.replace(
                current, position_ticket=position_ticket
            )
        return deal_ticket

    def _deal_entry(self, order: Mt5Order, volume: Decimal) -> tuple[DealEntry, int]:
        """IN opens or adds, OUT reduces or closes, INOUT reverses a netting
        position; a netting position keeps the ticket of the order that
        opened it."""
        existing = self._target_position(self._orders.get(order.ticket, order))
        if existing is None:
            return DealEntry.IN, order.ticket
        if existing.side is order.side:
            return DealEntry.IN, existing.ticket
        if volume <= existing.volume:
            return DealEntry.OUT, existing.ticket
        return DealEntry.INOUT, existing.ticket

    def _record_deal(
        self,
        order: Mt5Order,
        price: Decimal,
        volume: Decimal,
        entry: DealEntry,
        position_ticket: int,
    ) -> int:
        deal_ticket = next(self._next_deal)
        self._deals[deal_ticket] = Mt5Deal(
            ticket=deal_ticket,
            order_ticket=order.ticket,
            symbol=order.symbol,
            side=order.side,
            entry=entry,
            position_ticket=position_ticket,
            volume=volume,
            price=price,
            commission=Decimal(0),
            swap=Decimal(0),
            profit=Decimal(0),
            time_msc=self._clock.now_ms(),
            magic=order.magic,
            comment=order.comment,
        )
        return deal_ticket

    def _apply_position(self, order: Mt5Order, price: Decimal, volume: Decimal) -> None:
        signed = volume if order.side is OrderSide.BUY else -volume
        existing = self._target_position(self._orders.get(order.ticket, order))
        if existing is None:
            if signed == 0:
                return
            side = OrderSide.BUY if signed > 0 else OrderSide.SELL
            self._positions[order.ticket] = Mt5Position(
                ticket=order.ticket,
                symbol=order.symbol,
                side=side,
                volume=abs(signed),
                price_open=price,
                price_current=price,
                swap=Decimal(0),
                profit=Decimal(0),
                time_open=order.time_setup,
                magic=order.magic,
                comment=order.comment,
                stop_loss=order.stop_loss,
                take_profit=order.take_profit,
            )
            return

        existing_signed = existing.volume if existing.side is OrderSide.BUY else -existing.volume
        new_signed = existing_signed + signed
        if new_signed == 0:
            del self._positions[existing.ticket]
            return
        # Simplification (documented in ADR-025): a fill that flips the net
        # side does not blend the average price across the sign crossing.
        new_side = OrderSide.BUY if new_signed > 0 else OrderSide.SELL
        self._positions[existing.ticket] = Mt5Position(
            ticket=existing.ticket,
            symbol=order.symbol,
            side=new_side,
            volume=abs(new_signed),
            price_open=price,
            price_current=price,
            swap=existing.swap,
            profit=existing.profit,
            time_open=existing.time_open,
            magic=order.magic,
            comment=order.comment,
            stop_loss=existing.stop_loss,
            take_profit=existing.take_profit,
        )
