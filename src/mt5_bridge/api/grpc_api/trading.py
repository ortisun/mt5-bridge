"""The Trading service: the gRPC form of ``api.routes_orders``."""

from decimal import Decimal
from typing import Any

from google.protobuf.message import Message

from mt5_bridge.accounts import is_valid_alias
from mt5_bridge.api.errors import (
    ORDER_NOT_FOUND,
    SYMBOL_NOT_FOUND,
    UNSUPPORTED_VENUE_CAPABILITY,
    ProblemError,
    problem_for,
)
from mt5_bridge.api.grpc_api import convert
from mt5_bridge.api.grpc_api.calls import Service, invalid_value, record_audit, rpc
from mt5_bridge.api.grpc_api.generated import mt5_bridge_pb2 as pb
from mt5_bridge.api.grpc_api.generated import mt5_bridge_pb2_grpc as pb_grpc
from mt5_bridge.api.grpc_api.telemetry import Context
from mt5_bridge.api.routes_accounts import switcher_of
from mt5_bridge.api.run_on_worker import run_on_worker
from mt5_bridge.core.dead_man_switch import lease_audit_outcome
from mt5_bridge.core.history_filter import history_filter
from mt5_bridge.core.kill_switch_effects import apply_kill_switch_action
from mt5_bridge.core.order_service import RESOLVED_STATES, ReplaceOrderSpec, select_filling_mode
from mt5_bridge.core.order_shape import InvalidOrderShape, order_shape_faults
from mt5_bridge.core.rearm import REASON_MAX_LENGTH, rearm
from mt5_bridge.core.worker import CommandPriority
from mt5_bridge.mt5.models import NewOrderIntent

_PROTECTIONS = frozenset({"stop_loss", "take_profit"})


def _history_filters(request: pb.HistoryRequest) -> dict[str, Any]:
    return {
        "symbol": request.symbol if request.HasField("symbol") else None,
        "position_ticket": (
            request.position_ticket if request.HasField("position_ticket") else None
        ),
    }


class TradingService(Service, pb_grpc.TradingServicer):
    service_name = pb.DESCRIPTOR.services_by_name["Trading"].full_name

    def _audit(
        self, context: Context, rpc_name: str, request: Message | None, outcome: str
    ) -> None:
        record_audit(
            self.state,
            context,
            method=f"{self.service_name}/{rpc_name}",
            request=request,
            outcome=outcome,
        )

    @rpc
    async def ListOpenOrders(
        self, request: pb.ListOpenOrdersRequest, context: Context
    ) -> pb.ListOrdersResponse:
        state = self.state
        symbol = request.symbol if request.HasField("symbol") else None
        return pb.ListOrdersResponse(
            orders=[
                convert.order(e)
                for e in state.journal.list_open_no_transaction()
                if symbol is None or e.symbol == symbol
            ]
        )

    @rpc
    async def GetOrder(self, request: pb.GetOrderRequest, context: Context) -> pb.Order:
        state = self.state
        entry = state.journal.get_no_transaction(request.client_order_id)
        if entry is None:
            raise ProblemError(
                ORDER_NOT_FOUND, f"unknown client_order_id {request.client_order_id!r}"
            )
        return convert.order(entry)

    @rpc
    async def ListPositions(
        self, request: pb.ListPositionsRequest, context: Context
    ) -> pb.ListPositionsResponse:
        state = self.state
        positions = await run_on_worker(
            state.worker, CommandPriority.MARKET_POLL, lambda c: c.positions()
        )
        symbol = request.symbol if request.HasField("symbol") else None
        return pb.ListPositionsResponse(
            positions=[
                convert.position(p) for p in positions if symbol is None or p.symbol == symbol
            ]
        )

    @rpc
    async def GetPosition(self, request: pb.GetPositionRequest, context: Context) -> pb.Position:
        return convert.position(await self.state.order_service.get_position(request.ticket))

    @rpc
    async def AmendPosition(
        self, request: pb.AmendPositionRequest, context: Context
    ) -> pb.Position:
        changes: dict[str, Decimal | None] = {}
        for path in request.update_mask.paths:
            if path not in _PROTECTIONS:
                raise invalid_value("update_mask", f"{path!r} is not stop_loss or take_profit")
            value = convert.optional_decimal(request, path)
            if value is not None and value <= 0:
                raise invalid_value(path, "must be greater than zero; leave it out to remove it")
            changes[path] = value
        position = await self.state.order_service.amend_position(request.ticket, **changes)
        self._audit(context, "AmendPosition", request, "DONE")
        return convert.position(position)

    @rpc
    async def ClosePositionBy(
        self, request: pb.ClosePositionByRequest, context: Context
    ) -> pb.SubmitOrderResponse:
        if not request.client_order_id:
            raise invalid_value("client_order_id", "must not be empty")
        result = await self.state.order_service.close_position_by(
            client_order_id=request.client_order_id,
            position_ticket=request.ticket,
            opposite_ticket=request.opposite_ticket,
        )
        self._audit(context, "ClosePositionBy", request, result.entry.state.value)
        return pb.SubmitOrderResponse(order=convert.order(result.entry), replayed=result.replayed)

    @rpc
    async def ListHistoryOrders(
        self, request: pb.HistoryRequest, context: Context
    ) -> pb.ListHistoryOrdersResponse:
        state = self.state
        from_epoch, to_epoch = request.from_epoch, request.to_epoch
        orders = await run_on_worker(
            state.worker,
            CommandPriority.EXECUTION_POLL,
            lambda c: c.history_orders(from_epoch, to_epoch),
        )
        return pb.ListHistoryOrdersResponse(
            orders=[
                pb.HistoryOrder(
                    ticket=o.ticket,
                    symbol=o.symbol,
                    side=convert.ORDER_SIDE.to_pb(o.side),
                    order_type=convert.ORDER_TYPE.to_pb(o.order_type),
                    volume_initial=str(o.volume_initial),
                    volume_current=str(o.volume_current),
                    price_open=str(o.price_open),
                    time_setup=o.time_setup,
                    time_in_force=convert.TIME_IN_FORCE.to_pb(o.time_in_force),
                    position_ticket=o.position_ticket,
                )
                for o in history_filter(orders, **_history_filters(request))
            ]
        )

    @rpc
    async def ListHistoryDeals(
        self, request: pb.HistoryRequest, context: Context
    ) -> pb.ListHistoryDealsResponse:
        state = self.state
        from_epoch, to_epoch = request.from_epoch, request.to_epoch
        deals = await run_on_worker(
            state.worker,
            CommandPriority.EXECUTION_POLL,
            lambda c: c.history_deals(from_epoch, to_epoch),
        )
        return pb.ListHistoryDealsResponse(
            deals=[
                pb.Deal(
                    ticket=d.ticket,
                    order_ticket=d.order_ticket,
                    position_ticket=d.position_ticket,
                    entry=convert.DEAL_ENTRY.to_pb(d.entry),
                    symbol=d.symbol,
                    side=convert.ORDER_SIDE.to_pb(d.side),
                    volume=str(d.volume),
                    price=str(d.price),
                    commission=str(d.commission),
                    swap=str(d.swap),
                    profit=str(d.profit),
                    time_msc=d.time_msc,
                )
                for d in history_filter(deals, **_history_filters(request))
            ]
        )

    @rpc
    async def Heartbeat(
        self, request: pb.HeartbeatRequest, context: Context
    ) -> pb.HeartbeatResponse:
        """Every heartbeat (re)establishes the dead-man lease (plan §107)."""
        state = self.state
        state.dead_man_switch.heartbeat(now_ms=state.clock.now_ms())
        return pb.HeartbeatResponse()

    @rpc
    async def ReleaseHeartbeat(
        self, request: pb.ReleaseHeartbeatRequest, context: Context
    ) -> pb.HeartbeatRelease:
        """Ends a live dead-man lease; an expired one is kept for the sweep."""
        state = self.state
        outcome = state.dead_man_switch.release(now_ms=state.clock.now_ms())
        self._audit(context, "ReleaseHeartbeat", None, lease_audit_outcome(outcome))
        return pb.HeartbeatRelease(lease=convert.LEASE_RELEASE.to_pb(outcome))

    @rpc
    async def GetLimits(self, request: pb.GetLimitsRequest, context: Context) -> pb.Limits:
        """The limits loaded at boot (plan §107)."""
        state = self.state
        config = state.order_service.limits_config
        roots = state.order_service.position_limits
        allowlist = config.symbol_allowlist
        return pb.Limits(
            environment=state.settings.environment,
            symbol_allowlist=(
                None if allowlist is None else pb.SymbolAllowlist(symbols=sorted(allowlist))
            ),
            max_volume_per_order=str(config.max_volume_per_order),
            max_orders_per_minute=config.max_orders_per_minute,
            max_open_notional=str(config.max_open_notional),
            max_daily_loss=str(config.max_daily_loss),
            max_margin_ratio=(
                None if config.max_margin_ratio is None else str(config.max_margin_ratio)
            ),
            position_limits=(
                None
                if roots is None
                else pb.RootPositionLimits(
                    roots=[
                        pb.RootPositionLimit(
                            root=root,
                            max_position=int(limit.max_position),
                            max_order=None if limit.max_order is None else int(limit.max_order),
                            max_traded_per_day=(
                                None
                                if limit.max_traded_per_day is None
                                else int(limit.max_traded_per_day)
                            ),
                            window=None if limit.window is None else str(limit.window),
                        )
                        for root, limit in sorted(roots.roots.items())
                    ]
                )
            ),
        )

    @rpc
    async def CheckOrder(self, request: pb.OrderRequest, context: Context) -> pb.OrderCheck:
        state = self.state
        symbol = request.symbol
        side = convert.ORDER_SIDE.from_pb(request.side, field="side")
        order_type = convert.ORDER_TYPE.from_pb(request.type, field="type")
        time_in_force = convert.TIME_IN_FORCE.from_pb(request.time_in_force, field="time_in_force")
        volume = convert.decimal_from(request.volume, field="volume")
        stop_limit_price = convert.optional_decimal(request, "stop_limit_price")
        deviation = convert.optional_int(request, "deviation")
        expiration = convert.optional_int(request, "expiration")
        faults = order_shape_faults(
            order_type=order_type,
            time_in_force=time_in_force,
            expiration=expiration,
            stop_limit_price=stop_limit_price,
            deviation=deviation,
        )
        if faults:
            raise InvalidOrderShape(faults)
        symbol_info = await run_on_worker(
            state.worker, CommandPriority.ORDER, lambda c: c.symbol_info(symbol)
        )
        if symbol_info is None:
            raise ProblemError(SYMBOL_NOT_FOUND, f"unknown symbol {symbol!r}")
        filling_mode = select_filling_mode(symbol_info.filling_modes)
        if filling_mode is None:
            raise ProblemError(
                UNSUPPORTED_VENUE_CAPABILITY, "symbol advertises no supported filling mode"
            )
        intent = NewOrderIntent(
            symbol=symbol,
            side=side,
            order_type=order_type,
            volume=volume,
            price=convert.optional_decimal(request, "price"),
            stop_loss=convert.optional_decimal(request, "stop_loss"),
            take_profit=convert.optional_decimal(request, "take_profit"),
            time_in_force=time_in_force,
            filling_mode=filling_mode,
            expiration=expiration,
            magic=state.settings.magic,
            comment="check",
            stop_limit_price=stop_limit_price,
            deviation=deviation,
        )
        result = await run_on_worker(
            state.worker, CommandPriority.ORDER, lambda c: c.order_check(intent)
        )
        return pb.OrderCheck(
            retcode=int(result.retcode),
            comment=result.comment,
            balance=str(result.balance),
            equity=str(result.equity),
            margin=str(result.margin),
            margin_free=str(result.margin_free),
        )

    @rpc
    async def SubmitOrder(
        self, request: pb.OrderRequest, context: Context
    ) -> pb.SubmitOrderResponse:
        state = self.state
        result = await state.order_service.submit_order(
            client_order_id=request.client_order_id,
            symbol=request.symbol,
            side=convert.ORDER_SIDE.from_pb(request.side, field="side"),
            order_type=convert.ORDER_TYPE.from_pb(request.type, field="type"),
            volume=convert.decimal_from(request.volume, field="volume"),
            time_in_force=convert.TIME_IN_FORCE.from_pb(
                request.time_in_force, field="time_in_force"
            ),
            price=convert.optional_decimal(request, "price"),
            stop_loss=convert.optional_decimal(request, "stop_loss"),
            take_profit=convert.optional_decimal(request, "take_profit"),
            expiration=convert.optional_int(request, "expiration"),
            stop_limit_price=convert.optional_decimal(request, "stop_limit_price"),
            deviation=convert.optional_int(request, "deviation"),
            position_ticket=convert.optional_int(request, "position_ticket"),
        )
        self._audit(context, "SubmitOrder", request, result.entry.state.value)
        return pb.SubmitOrderResponse(order=convert.order(result.entry), replayed=result.replayed)

    @rpc
    async def AmendOrder(self, request: pb.AmendOrderRequest, context: Context) -> pb.Order:
        state = self.state
        entry = await state.order_service.amend_order(
            request.client_order_id,
            price=convert.optional_decimal(request, "price"),
            stop_loss=convert.optional_decimal(request, "stop_loss"),
            take_profit=convert.optional_decimal(request, "take_profit"),
            expiration=convert.optional_int(request, "expiration"),
            stop_limit_price=convert.optional_decimal(request, "stop_limit_price"),
        )
        self._audit(context, "AmendOrder", request, entry.state.value)
        return convert.order(entry)

    @rpc
    async def ReplaceOrder(
        self, request: pb.ReplaceOrderRequest, context: Context
    ) -> pb.ReplaceOrderResponse:
        state = self.state
        result = await state.order_service.replace_order(
            operation_id=request.operation_id,
            original_client_order_id=request.client_order_id,
            new_client_order_id=request.new_client_order_id,
            new_order=ReplaceOrderSpec(
                symbol=request.symbol,
                side=convert.ORDER_SIDE.from_pb(request.side, field="side"),
                order_type=convert.ORDER_TYPE.from_pb(request.type, field="type"),
                volume=convert.decimal_from(request.volume, field="volume"),
                time_in_force=convert.TIME_IN_FORCE.from_pb(
                    request.time_in_force, field="time_in_force"
                ),
                price=convert.optional_decimal(request, "price"),
                stop_loss=convert.optional_decimal(request, "stop_loss"),
                take_profit=convert.optional_decimal(request, "take_profit"),
                expiration=convert.optional_int(request, "expiration"),
                stop_limit_price=convert.optional_decimal(request, "stop_limit_price"),
                deviation=convert.optional_int(request, "deviation"),
            ),
        )
        self._audit(context, "ReplaceOrder", request, result.outcome.value)
        return pb.ReplaceOrderResponse(
            operation_id=request.operation_id,
            outcome=convert.REPLACE_OUTCOME.to_pb(result.outcome),
            original=None if result.original is None else convert.order(result.original),
            new=None if result.new is None else convert.order(result.new),
        )

    @rpc
    async def CancelOrder(self, request: pb.CancelOrderRequest, context: Context) -> pb.Order:
        state = self.state
        entry = await state.order_service.cancel_order(request.client_order_id)
        self._audit(context, "CancelOrder", request, entry.state.value)
        return convert.order(entry)

    @rpc
    async def ActivateKillSwitch(
        self, request: pb.ActivateKillSwitchRequest, context: Context
    ) -> pb.KillSwitchStatus:
        state = self.state
        action = convert.KILL_SWITCH_ACTION.from_pb(request.action, field="action")
        status = state.kill_switch.activate(
            action, reason="requested through the API", now=state.clock.now_utc()
        )
        # Activating the switch only flips its persisted state; the reduction
        # (plan §107 EmergencyReductionPolicy) is a deliberate, separate step so
        # the two effects are independently observable in the audit trail.
        effects = await apply_kill_switch_action(state.order_service, action)
        self._audit(context, "ActivateKillSwitch", request, status.state.value)
        return convert.kill_switch_status(status, effects)

    @rpc
    async def RearmKillSwitch(
        self, request: pb.RearmKillSwitchRequest, context: Context
    ) -> pb.KillSwitchStatus:
        state = self.state
        if not request.reason.strip() or len(request.reason) > REASON_MAX_LENGTH:
            raise invalid_value(
                "reason", f"a reason of 1 to {REASON_MAX_LENGTH} characters is required"
            )
        status = rearm(
            state.kill_switch, state.journal, reason=request.reason, now=state.clock.now_utc()
        )
        self._audit(context, "RearmKillSwitch", request, status.state.value)
        return convert.kill_switch_status(status)

    @rpc
    async def ListAccounts(
        self, request: pb.ListAccountsRequest, context: Context
    ) -> pb.ListAccountsResponse:
        accounts = await switcher_of(self.state).list_accounts()
        return pb.ListAccountsResponse(
            accounts=[
                pb.AccountEntry(
                    alias=account.entry.alias,
                    login=account.entry.login,
                    server=account.entry.server,
                    active=account.active,
                )
                for account in accounts
            ]
        )

    @rpc
    async def ActivateAccount(
        self, request: pb.ActivateAccountRequest, context: Context
    ) -> pb.AccountActivation:
        if not is_valid_alias(request.alias):
            raise invalid_value("alias", "must match [A-Za-z0-9._-]{1,64}")
        try:
            result = await switcher_of(self.state).activate(request.alias)
        except Exception as error:
            # A refused or blocked switch is audited too (plan §112).
            problem = problem_for(error)
            outcome = problem.code if problem is not None else "FAILED"
            self._audit(context, "ActivateAccount", request, outcome)
            raise
        self._audit(
            context, "ActivateAccount", request, "SWITCHED" if result.switched else "ALREADY_ACTIVE"
        )
        return pb.AccountActivation(
            account=pb.AccountEntry(
                alias=result.entry.alias,
                login=result.entry.login,
                server=result.entry.server,
                active=True,
            ),
            switched=result.switched,
        )

    @rpc
    async def ResolveOrder(self, request: pb.ResolveOrderRequest, context: Context) -> pb.Order:
        """The operator settles an UNKNOWN order by hand (plan §56)."""
        target = convert.ORDER_STATE.from_pb(request.state, field="state")
        if target not in RESOLVED_STATES:
            raise invalid_value("state", "must be FILLED, CANCELED, REJECTED or EXPIRED")
        if not request.reason.strip() or len(request.reason) > REASON_MAX_LENGTH:
            raise invalid_value(
                "reason", f"a reason of 1 to {REASON_MAX_LENGTH} characters is required"
            )
        entry = self.state.order_service.resolve_order(
            request.client_order_id, state=target, reason=request.reason
        )
        self._audit(context, "ResolveOrder", request, entry.state.value)
        return convert.order(entry)

    @rpc
    async def ReconcileOrder(self, request: pb.ReconcileOrderRequest, context: Context) -> pb.Order:
        """Re-examine one UNKNOWN order against the terminal (plan §56)."""
        state = self.state
        entry = await state.order_service.reconcile_order(request.client_order_id)
        self._audit(context, "ReconcileOrder", request, entry.state.value)
        return convert.order(entry)
