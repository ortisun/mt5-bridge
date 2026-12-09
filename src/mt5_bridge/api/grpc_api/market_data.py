"""The MarketData service: the gRPC form of ``api.routes_market``."""

from mt5_bridge.api.errors import SYMBOL_NOT_FOUND, ProblemError
from mt5_bridge.api.estimates import InvalidAmount, estimate_margin, estimate_profit
from mt5_bridge.api.grpc_api import convert
from mt5_bridge.api.grpc_api.calls import Service, invalid_value, rpc
from mt5_bridge.api.grpc_api.generated import mt5_bridge_pb2 as pb
from mt5_bridge.api.grpc_api.generated import mt5_bridge_pb2_grpc as pb_grpc
from mt5_bridge.api.grpc_api.telemetry import Context
from mt5_bridge.api.run_on_worker import run_on_worker
from mt5_bridge.core.clock_drift import within_threshold
from mt5_bridge.core.history_paging import (
    InvalidRangeError,
    plan_bar_pages,
    read_bar_page,
    read_tick_page,
    start_tick_page,
)
from mt5_bridge.core.trading_phase import classify_trading_phase
from mt5_bridge.core.worker import CommandPriority
from mt5_bridge.mt5.models import Bar, TickKind


def _bar(bar: Bar) -> pb.Bar:
    return pb.Bar(
        symbol=bar.symbol,
        timeframe=convert.TIMEFRAME.to_pb(bar.timeframe),
        time=bar.time,
        open=str(bar.open),
        high=str(bar.high),
        low=str(bar.low),
        close=str(bar.close),
        volume=str(bar.volume),
        real_volume=str(bar.real_volume),
    )


class MarketDataService(Service, pb_grpc.MarketDataServicer):
    service_name = pb.DESCRIPTOR.services_by_name["MarketData"].full_name

    @rpc
    async def GetHealth(self, request: pb.GetHealthRequest, context: Context) -> pb.Health:
        state = self.state
        terminal = await run_on_worker(
            state.worker, CommandPriority.MARKET_POLL, lambda c: c.terminal_info()
        )
        drift = state.clock_drift_state.drift_seconds
        last_poll = state.health.last_execution_poll_at
        return pb.Health(
            status="ok",
            terminal_connected=terminal.connected,
            algo_trading_enabled=terminal.algo_trading_enabled,
            kill_switch_state=convert.KILL_SWITCH_STATE.to_pb(state.kill_switch.status().state),
            clock_drift_seconds=drift,
            clock_drift_within_threshold=within_threshold(
                drift, state.settings.clock_drift_threshold_seconds
            ),
            auction_participation_supported=state.auction_participation_supported,
            tick_poll_latency_seconds=state.health.tick_poll_latency_seconds,
            bar_poll_latency_seconds=state.health.bar_poll_latency_seconds,
            execution_poll_latency_seconds=(
                None if last_poll is None else (state.clock.now_utc() - last_poll).total_seconds()
            ),
        )

    @rpc
    async def GetTerminal(self, request: pb.GetTerminalRequest, context: Context) -> pb.Terminal:
        state = self.state
        info = await run_on_worker(
            state.worker, CommandPriority.MARKET_POLL, lambda c: c.terminal_info()
        )
        return pb.Terminal(
            connected=info.connected,
            algo_trading_enabled=info.algo_trading_enabled,
            build=info.build,
            name=info.name,
            company=info.company,
            version=info.version,
            build_date=info.build_date,
        )

    @rpc
    async def GetAccount(self, request: pb.GetAccountRequest, context: Context) -> pb.Account:
        state = self.state
        account = await run_on_worker(
            state.worker, CommandPriority.MARKET_POLL, lambda c: c.account_info()
        )
        return pb.Account(
            login=account.login,
            balance=str(account.balance),
            equity=str(account.equity),
            margin=str(account.margin),
            margin_free=str(account.margin_free),
            currency=account.currency,
            position_accounting=convert.POSITION_ACCOUNTING.to_pb(account.position_accounting),
            trade_allowed=account.trade_allowed,
            alias=state.active_account.alias,
            server=account.server,
        )

    @rpc
    async def ListSymbols(
        self, request: pb.ListSymbolsRequest, context: Context
    ) -> pb.ListSymbolsResponse:
        state = self.state
        group = request.group if request.HasField("group") else None
        symbols = await run_on_worker(
            state.worker, CommandPriority.MARKET_POLL, lambda c: c.symbols(group)
        )
        return pb.ListSymbolsResponse(
            symbols=[
                pb.SymbolSummary(
                    name=s.name,
                    description=s.description,
                    is_continuous_series=s.is_continuous_series,
                    trading_allowed=s.trading_allowed,
                )
                for s in symbols
            ]
        )

    @rpc
    async def GetSymbol(self, request: pb.GetSymbolRequest, context: Context) -> pb.SymbolDetail:
        state = self.state
        symbol = request.symbol
        info = await run_on_worker(
            state.worker, CommandPriority.MARKET_POLL, lambda c: c.symbol_info(symbol)
        )
        if info is None:
            raise ProblemError(SYMBOL_NOT_FOUND, f"unknown symbol {symbol!r}")
        local_now = state.trading_day_policy.localize(state.clock.now_utc())
        phase = classify_trading_phase(info, now=local_now, auction_window=state.auction_window)
        return pb.SymbolDetail(
            name=info.name,
            description=info.description,
            is_continuous_series=info.is_continuous_series,
            trading_allowed=info.trading_allowed,
            tick_size=str(info.tick_size),
            volume_min=str(info.volume_min),
            volume_max=str(info.volume_max),
            volume_step=str(info.volume_step),
            filling_modes=[
                convert.FILLING_MODE.to_pb(m)
                for m in sorted(info.filling_modes, key=lambda m: m.value)
            ],
            time_in_force_modes=[
                convert.TIME_IN_FORCE.to_pb(t)
                for t in sorted(info.time_in_force_modes, key=lambda t: t.value)
            ],
            trading_phase=convert.TRADING_PHASE.to_pb(phase),
        )

    @rpc
    async def ListBars(self, request: pb.ListBarsRequest, context: Context) -> pb.ListBarsResponse:
        state = self.state
        symbol = request.symbol
        timeframe = convert.TIMEFRAME.from_pb(request.timeframe, field="timeframe")
        page = request.page if request.HasField("page") else 1
        try:
            plan = plan_bar_pages(
                timeframe=timeframe,
                from_epoch=request.from_epoch,
                to_epoch=request.to_epoch,
            )
            plan.window(page)
        except InvalidRangeError as error:
            raise invalid_value(error.field, error.detail) from error
        bars = await run_on_worker(
            state.worker,
            CommandPriority.MARKET_POLL,
            lambda c: read_bar_page(c, symbol, timeframe, plan, page),
        )
        return pb.ListBarsResponse(
            symbol=symbol,
            timeframe=request.timeframe,
            from_epoch=request.from_epoch,
            to_epoch=request.to_epoch,
            page=page,
            total_pages=plan.total_pages,
            next_page=page + 1 if page < plan.total_pages else None,
            bars=[_bar(b) for b in bars],
        )

    @rpc
    async def GetLatestTick(
        self, request: pb.GetLatestTickRequest, context: Context
    ) -> pb.GetLatestTickResponse:
        state = self.state
        symbol = request.symbol
        latest = await run_on_worker(
            state.worker, CommandPriority.MARKET_POLL, lambda c: c.symbol_tick(symbol)
        )
        return pb.GetLatestTickResponse(tick=None if latest is None else convert.tick(latest))

    @rpc
    async def ListTicks(
        self, request: pb.ListTicksRequest, context: Context
    ) -> pb.ListTicksResponse:
        state = self.state
        symbol = request.symbol
        from_time_msc, to_time_msc = request.from_time_msc, request.to_time_msc
        try:
            position = start_tick_page(
                from_time_msc=from_time_msc,
                to_time_msc=to_time_msc,
                cursor=request.cursor if request.HasField("cursor") else None,
            )
        except InvalidRangeError as error:
            raise invalid_value(error.field, error.detail) from error
        kind = (
            TickKind.TRADE
            if request.kind == pb.TICK_KIND_UNSPECIFIED
            else convert.TICK_KIND.from_pb(request.kind, field="kind")
        )
        page = await run_on_worker(
            state.worker,
            CommandPriority.MARKET_POLL,
            lambda c: read_tick_page(
                c,
                symbol,
                from_time_msc=from_time_msc,
                to_time_msc=to_time_msc,
                position=position,
                kind=kind,
            ),
        )
        return pb.ListTicksResponse(
            symbol=symbol,
            kind=convert.TICK_KIND.to_pb(kind),
            from_time_msc=from_time_msc,
            to_time_msc=to_time_msc,
            next_cursor=None if page.next_cursor is None else page.next_cursor.encode(),
            ticks=[convert.tick(t) for t in page.ticks],
        )

    @rpc
    async def GetBook(self, request: pb.GetBookRequest, context: Context) -> pb.GetBookResponse:
        state = self.state
        symbol = request.symbol
        levels = await run_on_worker(
            state.worker, CommandPriority.MARKET_POLL, lambda c: c.order_book(symbol)
        )
        state.book_subscriptions.touch(symbol, now=state.clock.now_utc())
        return pb.GetBookResponse(
            levels=[
                pb.BookLevel(
                    side=convert.BOOK_SIDE.to_pb(level.side),
                    price=str(level.price),
                    volume=str(level.volume),
                )
                for level in levels or ()
            ]
        )

    @rpc
    async def GetSymbolMargin(
        self, request: pb.GetSymbolMarginRequest, context: Context
    ) -> pb.MarginEstimate:
        side = convert.ORDER_SIDE.from_pb(request.side, field="side")
        volume = convert.decimal_from(request.volume, field="volume")
        price = convert.decimal_from(request.price, field="price")
        try:
            estimate = await estimate_margin(
                self.state, symbol=request.symbol, side=side, volume=volume, price=price
            )
        except InvalidAmount as error:
            raise invalid_value(error.field, error.detail) from error
        return pb.MarginEstimate(
            symbol=request.symbol,
            side=request.side,
            volume=str(volume),
            price=str(price),
            margin=str(estimate.margin),
            currency=estimate.currency,
        )

    @rpc
    async def GetSymbolProfit(
        self, request: pb.GetSymbolProfitRequest, context: Context
    ) -> pb.ProfitEstimate:
        side = convert.ORDER_SIDE.from_pb(request.side, field="side")
        volume = convert.decimal_from(request.volume, field="volume")
        price_open = convert.decimal_from(request.price_open, field="price_open")
        price_close = convert.decimal_from(request.price_close, field="price_close")
        try:
            estimate = await estimate_profit(
                self.state,
                symbol=request.symbol,
                side=side,
                volume=volume,
                price_open=price_open,
                price_close=price_close,
            )
        except InvalidAmount as error:
            raise invalid_value(error.field, error.detail) from error
        return pb.ProfitEstimate(
            symbol=request.symbol,
            side=request.side,
            volume=str(volume),
            price_open=str(price_open),
            price_close=str(price_close),
            profit=str(estimate.profit),
            currency=estimate.currency,
        )
