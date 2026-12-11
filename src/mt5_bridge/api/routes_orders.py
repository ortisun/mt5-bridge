"""Orders, positions, history, order lifecycle, kill switch, heartbeat."""

import hashlib
from decimal import Decimal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from mt5_bridge.api.app_state import get_state
from mt5_bridge.api.errors import (
    ORDER_NOT_FOUND,
    SYMBOL_NOT_FOUND,
    UNSUPPORTED_VENUE_CAPABILITY,
    VALIDATION_ERROR,
    ProblemError,
)
from mt5_bridge.api.run_on_worker import run_on_worker
from mt5_bridge.api.schemas import (
    AmendOrderRequest,
    AmendPositionRequest,
    ClosePositionByRequest,
    DealResponse,
    HeartbeatReleaseResponse,
    HistoryOrderResponse,
    KillSwitchActivationResponse,
    KillSwitchRequest,
    KillSwitchResponse,
    LimitsResponse,
    OrderCheckResponse,
    OrderResponse,
    PositionResponse,
    ReplaceOrderRequest,
    ReplaceOrderResponse,
    ResolveOrderRequest,
    RootPositionLimitResponse,
    SubmitOrderRequest,
)
from mt5_bridge.core.dead_man_switch import lease_audit_outcome
from mt5_bridge.core.history_filter import history_filter
from mt5_bridge.core.kill_switch import KillSwitchAction
from mt5_bridge.core.kill_switch_effects import apply_kill_switch_action
from mt5_bridge.core.oms_state import BridgeOrderState
from mt5_bridge.core.order_journal import JournalEntry
from mt5_bridge.core.order_service import ReplaceOrderSpec, select_filling_mode
from mt5_bridge.core.order_shape import InvalidOrderShape, order_shape_faults
from mt5_bridge.core.rearm import REASON_MAX_LENGTH, rearm
from mt5_bridge.core.worker import CommandPriority
from mt5_bridge.mt5.models import Mt5Position, NewOrderIntent

router = APIRouter(prefix="/v1", tags=["orders"])


def _entry_to_response(entry: JournalEntry) -> OrderResponse:
    return OrderResponse(
        client_order_id=entry.client_order_id,
        symbol=entry.symbol,
        side=entry.side,
        order_type=entry.order_type,
        volume=entry.volume,
        price=entry.price,
        time_in_force=entry.time_in_force,
        state=entry.state,
        ticket=entry.ticket,
        mt5_retcode=entry.mt5_retcode,
        mt5_last_error=entry.mt5_last_error,
        reason=entry.reason,
        stop_limit_price=entry.stop_limit_price,
        position_ticket=entry.position_ticket,
        position_by_ticket=entry.position_by_ticket,
    )


def position_response(position: Mt5Position) -> PositionResponse:
    return PositionResponse(
        ticket=position.ticket,
        symbol=position.symbol,
        side=position.side,
        volume=position.volume,
        price_open=position.price_open,
        price_current=position.price_current,
        stop_loss=position.stop_loss,
        take_profit=position.take_profit,
        swap=position.swap,
        profit=position.profit,
        time_open=position.time_open,
        magic=position.magic,
        comment=position.comment,
    )


def _payload_hash(body: BaseModel) -> str:
    return hashlib.sha256(body.model_dump_json().encode()).hexdigest()


@router.get("/orders", response_model=list[OrderResponse])
async def list_open_orders(*, request: Request, symbol: str | None = None) -> list[OrderResponse]:
    state = get_state(request)
    return [
        _entry_to_response(e)
        for e in state.journal.list_open_no_transaction()
        if symbol is None or e.symbol == symbol
    ]


@router.get("/orders/{client_order_id}", response_model=OrderResponse)
async def get_order(
    client_order_id: str,
    *,
    request: Request,
) -> OrderResponse:
    state = get_state(request)
    entry = state.journal.get_no_transaction(client_order_id)
    if entry is None:
        raise ProblemError(ORDER_NOT_FOUND, f"unknown client_order_id {client_order_id!r}")
    return _entry_to_response(entry)


@router.get("/positions", response_model=list[PositionResponse])
async def positions(*, request: Request, symbol: str | None = None) -> list[PositionResponse]:
    state = get_state(request)
    raw = await run_on_worker(state.worker, CommandPriority.MARKET_POLL, lambda c: c.positions())
    return [position_response(p) for p in raw if symbol is None or p.symbol == symbol]


@router.get("/positions/{ticket}", response_model=PositionResponse)
async def get_position(ticket: int, *, request: Request) -> PositionResponse:
    state = get_state(request)
    return position_response(await state.order_service.get_position(ticket))


@router.patch("/positions/{ticket}", response_model=PositionResponse)
async def amend_position(
    ticket: int, body: AmendPositionRequest, *, request: Request
) -> PositionResponse:
    """Set a position's protections (merge patch: absent keeps, null removes)."""
    state = get_state(request)
    changes: dict[str, Decimal | None] = {
        name: getattr(body, name)
        for name in ("stop_loss", "take_profit")
        if name in body.model_fields_set
    }
    faults = [
        {"pointer": f"#/{name}", "detail": "must be greater than zero; send null to remove it"}
        for name, value in changes.items()
        if value is not None and value <= 0
    ]
    if faults:
        raise ProblemError(VALIDATION_ERROR, "a protection must be a positive price", errors=faults)
    position = await state.order_service.amend_position(ticket, **changes)
    state.audit.record(
        now=state.clock.now_utc(),
        account_id=state.expected_account_id,
        method="PATCH",
        path=f"/v1/positions/{ticket}",
        payload_hash=_payload_hash(body),
        outcome="DONE",
        client=request.client,
    )
    return position_response(position)


@router.post("/positions/{ticket}/close-by", response_model=OrderResponse)
async def close_position_by(
    ticket: int, body: ClosePositionByRequest, response: Response, *, request: Request
) -> OrderResponse:
    """Close a position against an opposite one (hedging accounts)."""
    state = get_state(request)
    result = await state.order_service.close_position_by(
        client_order_id=body.client_order_id,
        position_ticket=ticket,
        opposite_ticket=body.opposite_ticket,
    )
    response.status_code = 200 if result.replayed else 201
    state.audit.record(
        now=state.clock.now_utc(),
        account_id=state.expected_account_id,
        method="POST",
        path=f"/v1/positions/{ticket}/close-by",
        payload_hash=_payload_hash(body),
        outcome=result.entry.state.value,
        client=request.client,
    )
    return _entry_to_response(result.entry)


@router.get("/history/orders", response_model=list[HistoryOrderResponse])
async def history_orders(
    *,
    request: Request,
    from_epoch: int,
    to_epoch: int,
    symbol: str | None = None,
    position_ticket: int | None = None,
) -> list[HistoryOrderResponse]:
    state = get_state(request)
    raw = await run_on_worker(
        state.worker,
        CommandPriority.EXECUTION_POLL,
        lambda c: c.history_orders(from_epoch, to_epoch),
    )
    return [
        HistoryOrderResponse(
            ticket=o.ticket,
            symbol=o.symbol,
            side=o.side,
            order_type=o.order_type,
            volume_initial=o.volume_initial,
            volume_current=o.volume_current,
            price_open=o.price_open,
            time_setup=o.time_setup,
            time_in_force=o.time_in_force,
            position_ticket=o.position_ticket,
        )
        for o in history_filter(raw, symbol=symbol, position_ticket=position_ticket)
    ]


@router.get("/history/deals", response_model=list[DealResponse])
async def history_deals(
    *,
    request: Request,
    from_epoch: int,
    to_epoch: int,
    symbol: str | None = None,
    position_ticket: int | None = None,
) -> list[DealResponse]:
    state = get_state(request)
    raw = await run_on_worker(
        state.worker,
        CommandPriority.EXECUTION_POLL,
        lambda c: c.history_deals(from_epoch, to_epoch),
    )
    return [
        DealResponse(
            ticket=d.ticket,
            order_ticket=d.order_ticket,
            position_ticket=d.position_ticket,
            symbol=d.symbol,
            side=d.side,
            entry=d.entry,
            volume=d.volume,
            price=d.price,
            commission=d.commission,
            swap=d.swap,
            profit=d.profit,
            time_msc=d.time_msc,
        )
        for d in history_filter(raw, symbol=symbol, position_ticket=position_ticket)
    ]


@router.post("/orders/check", response_model=OrderCheckResponse)
async def check_order(
    body: SubmitOrderRequest,
    *,
    request: Request,
) -> OrderCheckResponse:
    state = get_state(request)
    faults = order_shape_faults(
        order_type=body.type,
        time_in_force=body.time_in_force,
        expiration=body.expiration,
        stop_limit_price=body.stop_limit_price,
        deviation=body.deviation,
    )
    if faults:
        raise InvalidOrderShape(faults)
    symbol_info = await run_on_worker(
        state.worker, CommandPriority.ORDER, lambda c: c.symbol_info(body.symbol)
    )
    if symbol_info is None:
        raise ProblemError(SYMBOL_NOT_FOUND, f"unknown symbol {body.symbol!r}")
    filling_mode = select_filling_mode(symbol_info.filling_modes)
    if filling_mode is None:
        raise ProblemError(
            UNSUPPORTED_VENUE_CAPABILITY, "symbol advertises no supported filling mode"
        )
    intent = NewOrderIntent(
        symbol=body.symbol,
        side=body.side,
        order_type=body.type,
        volume=body.volume,
        price=body.price,
        stop_loss=body.stop_loss,
        take_profit=body.take_profit,
        time_in_force=body.time_in_force,
        filling_mode=filling_mode,
        expiration=body.expiration,
        magic=state.settings.magic,
        comment="check",
        stop_limit_price=body.stop_limit_price,
        deviation=body.deviation,
    )
    result = await run_on_worker(
        state.worker, CommandPriority.ORDER, lambda c: c.order_check(intent)
    )
    return OrderCheckResponse(
        retcode=int(result.retcode),
        comment=result.comment,
        balance=result.balance,
        equity=result.equity,
        margin=result.margin,
        margin_free=result.margin_free,
    )


@router.post("/orders", response_model=OrderResponse)
async def submit_order(
    body: SubmitOrderRequest,
    response: Response,
    *,
    request: Request,
) -> OrderResponse:
    state = get_state(request)
    payload_hash = _payload_hash(body)
    result = await state.order_service.submit_order(
        client_order_id=body.client_order_id,
        symbol=body.symbol,
        side=body.side,
        order_type=body.type,
        volume=body.volume,
        time_in_force=body.time_in_force,
        price=body.price,
        stop_loss=body.stop_loss,
        take_profit=body.take_profit,
        expiration=body.expiration,
        stop_limit_price=body.stop_limit_price,
        deviation=body.deviation,
        position_ticket=body.position_ticket,
    )
    response.status_code = 200 if result.replayed else 201
    state.audit.record(
        now=state.clock.now_utc(),
        account_id=state.expected_account_id,
        method="POST",
        path="/v1/orders",
        payload_hash=payload_hash,
        outcome=result.entry.state.value,
        client=request.client,
    )
    return _entry_to_response(result.entry)


@router.post("/orders/{client_order_id}/reconcile", response_model=OrderResponse)
async def reconcile_order(client_order_id: str, *, request: Request) -> OrderResponse:
    """Re-examine one UNKNOWN order against the terminal (plan §56)."""
    state = get_state(request)
    entry = await state.order_service.reconcile_order(client_order_id)
    state.audit.record(
        now=state.clock.now_utc(),
        account_id=state.expected_account_id,
        method="POST",
        path=f"/v1/orders/{client_order_id}/reconcile",
        payload_hash=None,
        outcome=entry.state.value,
        client=request.client,
    )
    return _entry_to_response(entry)


@router.post("/orders/{client_order_id}/resolve", response_model=OrderResponse)
async def resolve_order(
    client_order_id: str, body: ResolveOrderRequest, *, request: Request
) -> OrderResponse:
    """The operator settles an UNKNOWN order by hand (plan §56)."""
    state = get_state(request)
    entry = state.order_service.resolve_order(
        client_order_id, state=BridgeOrderState(body.state), reason=body.reason
    )
    state.audit.record(
        now=state.clock.now_utc(),
        account_id=state.expected_account_id,
        method="POST",
        path=f"/v1/orders/{client_order_id}/resolve",
        payload_hash=None,
        outcome=entry.state.value,
        detail=entry.reason,
        client=request.client,
    )
    return _entry_to_response(entry)


@router.patch("/orders/{client_order_id}", response_model=OrderResponse)
async def amend_order(
    client_order_id: str,
    body: AmendOrderRequest,
    *,
    request: Request,
) -> OrderResponse:
    state = get_state(request)
    entry = await state.order_service.amend_order(
        client_order_id,
        price=body.price,
        stop_loss=body.stop_loss,
        take_profit=body.take_profit,
        expiration=body.expiration,
        stop_limit_price=body.stop_limit_price,
    )
    state.audit.record(
        now=state.clock.now_utc(),
        account_id=state.expected_account_id,
        method="PATCH",
        path=f"/v1/orders/{client_order_id}",
        payload_hash=_payload_hash(body),
        outcome=entry.state.value,
        client=request.client,
    )
    return _entry_to_response(entry)


@router.post("/orders/{client_order_id}/replace", response_model=ReplaceOrderResponse)
async def replace_order(
    client_order_id: str,
    body: ReplaceOrderRequest,
    *,
    request: Request,
) -> ReplaceOrderResponse:
    state = get_state(request)
    result = await state.order_service.replace_order(
        operation_id=body.operation_id,
        original_client_order_id=client_order_id,
        new_client_order_id=body.new_client_order_id,
        new_order=ReplaceOrderSpec(
            symbol=body.symbol,
            side=body.side,
            order_type=body.type,
            volume=body.volume,
            time_in_force=body.time_in_force,
            price=body.price,
            stop_loss=body.stop_loss,
            take_profit=body.take_profit,
            expiration=body.expiration,
            stop_limit_price=body.stop_limit_price,
            deviation=body.deviation,
        ),
    )
    state.audit.record(
        now=state.clock.now_utc(),
        account_id=state.expected_account_id,
        method="POST",
        path=f"/v1/orders/{client_order_id}/replace",
        payload_hash=_payload_hash(body),
        outcome=result.outcome.value,
        client=request.client,
    )
    return ReplaceOrderResponse(
        operation_id=body.operation_id,
        outcome=result.outcome,
        original=_entry_to_response(result.original) if result.original else None,
        new=_entry_to_response(result.new) if result.new else None,
    )


@router.delete("/orders/{client_order_id}", response_model=OrderResponse)
async def cancel_order(
    client_order_id: str,
    *,
    request: Request,
) -> OrderResponse:
    state = get_state(request)
    entry = await state.order_service.cancel_order(client_order_id)
    state.audit.record(
        now=state.clock.now_utc(),
        account_id=state.expected_account_id,
        method="DELETE",
        path=f"/v1/orders/{client_order_id}",
        payload_hash=None,
        outcome=entry.state.value,
        client=request.client,
    )
    return _entry_to_response(entry)


@router.post("/kill-switch", response_model=KillSwitchActivationResponse)
async def activate_kill_switch(
    body: KillSwitchRequest,
    *,
    request: Request,
) -> KillSwitchActivationResponse:
    state = get_state(request)
    try:
        action = KillSwitchAction(body.action)
    except ValueError as error:
        detail = f"unknown kill-switch action {body.action!r}"
        raise ProblemError(
            VALIDATION_ERROR, detail, errors=[{"pointer": "#/action", "detail": detail}]
        ) from error
    status = state.kill_switch.activate(
        action, reason="requested through the API", now=state.clock.now_utc()
    )
    # Activating the switch only flips its persisted state; the actual
    # reduction (plan §107 EmergencyReductionPolicy) is a deliberate,
    # separate step so the two effects are independently observable in the
    # audit trail.
    effects = await apply_kill_switch_action(state.order_service, action)
    state.audit.record(
        now=state.clock.now_utc(),
        account_id=state.expected_account_id,
        method="POST",
        path="/v1/kill-switch",
        payload_hash=_payload_hash(body),
        outcome=status.state.value,
        client=request.client,
    )
    return KillSwitchActivationResponse(
        state=status.state.value,
        reason=status.reason,
        updated_at=status.updated_at.isoformat(),
        canceled=list(effects.canceled),
        cancel_failed=list(effects.cancel_failed),
        closing_orders=[_entry_to_response(entry) for entry in effects.closing_orders],
        flat=effects.flat,
    )


@router.delete("/kill-switch", response_model=KillSwitchResponse)
async def rearm_kill_switch(*, request: Request, reason: str = "") -> KillSwitchResponse:
    """The operator's rearm, with a reason; refused while an order is
    UNKNOWN (plan §107)."""
    state = get_state(request)
    if not reason.strip() or len(reason) > REASON_MAX_LENGTH:
        detail = f"a reason of 1 to {REASON_MAX_LENGTH} characters is required"
        raise ProblemError(
            VALIDATION_ERROR,
            f"reason: {detail}",
            errors=[{"in": "query", "parameter": "reason", "detail": detail}],
        )
    status = rearm(state.kill_switch, state.journal, reason=reason, now=state.clock.now_utc())
    state.audit.record(
        now=state.clock.now_utc(),
        account_id=state.expected_account_id,
        method="DELETE",
        path="/v1/kill-switch",
        payload_hash=None,
        outcome=status.state.value,
        detail=status.reason,
        client=request.client,
    )
    return KillSwitchResponse(
        state=status.state.value, reason=status.reason, updated_at=status.updated_at.isoformat()
    )


def _whole(value: Decimal | None) -> int | None:
    return None if value is None else int(value)


@router.get("/limits", response_model=LimitsResponse)
async def limits(*, request: Request) -> LimitsResponse:
    """The limits loaded at boot, which every new order is checked against
    (plan §107); they change only with a restart."""
    state = get_state(request)
    config = state.order_service.limits_config
    roots = state.order_service.position_limits
    allowlist = config.symbol_allowlist
    return LimitsResponse(
        environment=state.settings.environment,
        symbol_allowlist=None if allowlist is None else sorted(allowlist),
        max_volume_per_order=config.max_volume_per_order,
        max_orders_per_minute=config.max_orders_per_minute,
        max_open_notional=config.max_open_notional,
        max_daily_loss=config.max_daily_loss,
        max_margin_ratio=config.max_margin_ratio,
        position_limits=(
            None
            if roots is None
            else [
                RootPositionLimitResponse(
                    root=root,
                    max_position=int(limit.max_position),
                    max_order=_whole(limit.max_order),
                    max_traded_per_day=_whole(limit.max_traded_per_day),
                    window=None if limit.window is None else str(limit.window),
                )
                for root, limit in sorted(roots.roots.items())
            ]
        ),
    )


@router.post("/heartbeat", status_code=204)
async def heartbeat(*, request: Request) -> None:
    """Every heartbeat (re)establishes the dead-man lease (plan §107)."""
    state = get_state(request)
    state.dead_man_switch.heartbeat(now_ms=state.clock.now_ms())
    return None


@router.delete("/heartbeat", response_model=HeartbeatReleaseResponse)
async def release_heartbeat(*, request: Request) -> HeartbeatReleaseResponse:
    """A client that ends its work releases the dead-man lease, so its
    silence afterwards cancels nothing (plan §107). An expired lease is kept
    for the sweep."""
    state = get_state(request)
    outcome = state.dead_man_switch.release(now_ms=state.clock.now_ms())
    state.audit.record(
        now=state.clock.now_utc(),
        account_id=state.expected_account_id,
        method="DELETE",
        path="/v1/heartbeat",
        payload_hash=None,
        outcome=lease_audit_outcome(outcome),
        client=request.client,
    )
    return HeartbeatReleaseResponse(lease=outcome.value)
