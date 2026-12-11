"""Orchestrates idempotent submit/cancel/replace/amend (plan §114, §56, §86).

The only place that calls the terminal for order lifecycle operations. Every
path ends in exactly one of two committed transactions: the journal's
initial ``RECEIVED`` insert, or a later ``record_result``-plus-sequence-log
append — never a partial write of one without the other (the "share a local
transaction" requirement). A lost response from the terminal always resolves
to ``UNKNOWN``, never a blind retry (§56).
"""

import asyncio
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from time import perf_counter
from typing import TypeVar

from opentelemetry import trace

from mt5_bridge.accounts import ActiveAccount
from mt5_bridge.clock import Clock
from mt5_bridge.core.clock_drift import ClockDriftState, within_threshold
from mt5_bridge.core.daily_loss_baseline import TradingDayPolicy
from mt5_bridge.core.database import BridgeDatabase
from mt5_bridge.core.dead_man_switch import DeadManSwitch
from mt5_bridge.core.emergency_actions import cancel_all_open_orders, flatten_positions
from mt5_bridge.core.execution_events import finalize_and_publish
from mt5_bridge.core.kill_switch import KillSwitch
from mt5_bridge.core.limits_guard import LimitsConfig, LimitsDecision, LimitsGuard, LimitsState
from mt5_bridge.core.metrics_port import Metrics
from mt5_bridge.core.oms_state import (
    BridgeOrderState,
    ReplaceOutcome,
    finished,
    map_terminal_state,
)
from mt5_bridge.core.order_journal import JournalEntry, OrderJournal, ReceiveOutcome
from mt5_bridge.core.order_shape import (
    InvalidOrderShape,
    ShapeFault,
    amend_shape_faults,
    order_shape_faults,
)
from mt5_bridge.core.position_limits import (
    PositionLimits,
    order_size_fault,
    position_limit_fault,
    traded_today_fault,
    window_fault,
    working_orders,
)
from mt5_bridge.core.quote_policy import conservative_notional_price
from mt5_bridge.core.reconciliation import classify_unconfirmed, derive_tag
from mt5_bridge.core.replace_operations import ReceiveOutcome as ReplaceReceiveOutcome
from mt5_bridge.core.replace_operations import ReplaceOperationRow, ReplaceOperationStore
from mt5_bridge.core.sequence_log import SequenceLog
from mt5_bridge.core.terminal_watchdog import TerminalWatchdogState
from mt5_bridge.core.tracing import traced
from mt5_bridge.core.worker import (
    BridgeWorker,
    CommandPriority,
    WorkerQueueSaturated,
    WorkerStopped,
)
from mt5_bridge.mt5.client import Mt5Client
from mt5_bridge.mt5.errors import Mt5ConnectionLost
from mt5_bridge.mt5.models import (
    FillingMode,
    ModifyOrderRequest,
    ModifyPositionRequest,
    Mt5Deal,
    Mt5Order,
    Mt5Position,
    Mt5RetCode,
    NewOrderIntent,
    OrderSendResult,
    OrderSide,
    OrderType,
    PositionAccounting,
    TimeInForce,
)
from mt5_bridge.mt5.retcodes import UnrecognizedRetcode

T = TypeVar("T")

_FILLING_MODE_PREFERENCE = (FillingMode.RETURN, FillingMode.IOC, FillingMode.FOK)
_DEFAULT_RECONCILIATION_WINDOW = timedelta(hours=24)
_DEFAULT_QUOTE_MAX_AGE_SECONDS = 5.0


class IdempotencyConflict(Exception):
    def __init__(self, key: str) -> None:
        super().__init__(f"{key!r} was already used with a different payload")
        self.key = key


class OrderNotFound(Exception):
    def __init__(self, client_order_id: str) -> None:
        super().__init__(f"no journal entry for client_order_id {client_order_id!r}")
        self.client_order_id = client_order_id


class NotReconcilable(ValueError):
    """Only UNKNOWN or RECEIVED entries can be reconciled on demand."""


class OrderNotAmendable(ValueError):
    """Only an ACKNOWLEDGED entry with a ticket can be amended."""


class AmendRefused(Exception):
    """A pre-trade control refused an amend (plan §107); the order is
    unchanged and nothing reached the terminal."""

    def __init__(self, client_order_id: str, reason: str) -> None:
        super().__init__(f"amend of {client_order_id!r} refused: {reason}")
        self.reason = reason


class PositionNotFound(Exception):
    def __init__(self, ticket: int) -> None:
        super().__init__(f"no open position with ticket {ticket}")
        self.ticket = ticket


class PositionsNotOpposite(ValueError):
    """A close-by needs two opposite positions of one symbol."""


class CloseByUnsupported(Exception):
    """Close-by exists on hedging accounts only; a netting account holds one
    position per symbol, which an opposite order already closes."""


class TradeRequestRejected(Exception):
    """The trade server refused a request that has no journal entry of its
    own (a position's protections): the refusal is the answer, carrying the
    terminal's retcode."""

    def __init__(self, retcode: int, comment: str) -> None:
        super().__init__(f"the trade server refused the request: {comment} (retcode {retcode})")
        self.mt5_retcode = retcode


@dataclass(frozen=True, slots=True)
class _MovedExposure:
    """An amended order's prices, once LimitsGuard approved them."""

    price: Decimal
    stop_limit_price: Decimal | None
    recorded_bound: Decimal | None
    """The bound a STOP_LIMIT order records (the higher of its two prices);
    ``None`` for an order whose own price is its exposure."""
    notional_price: Decimal
    notional: Decimal
    """The order's exposure at the new bound, in the account currency."""
    """The price its exposure is counted at."""


def state_after_send(retcode: Mt5RetCode, *, executes_now: bool) -> BridgeOrderState:
    """The journal state an ``order_send`` answer leaves an order in.

    DONE_PARTIAL filled part of the order: PARTIALLY_FILLED, still open, so
    its whole volume keeps counting until the poller sees the rest. TIMEOUT
    does not say whether the request reached the trade server: UNKNOWN, as a
    lost answer, never a guessed REJECTED that would free its exposure.
    """
    if retcode is Mt5RetCode.DONE:
        return BridgeOrderState.FILLED if executes_now else BridgeOrderState.ACKNOWLEDGED
    if retcode is Mt5RetCode.PLACED:
        return BridgeOrderState.ACKNOWLEDGED
    if retcode is Mt5RetCode.DONE_PARTIAL:
        return BridgeOrderState.PARTIALLY_FILLED
    if retcode is Mt5RetCode.TIMEOUT:
        return BridgeOrderState.UNKNOWN
    return BridgeOrderState.REJECTED


def _close_by_state(retcode: Mt5RetCode) -> BridgeOrderState:
    """A close-by is never in the terminal's order lists, so nothing would
    later close a row left PARTIALLY_FILLED. It only lowers exposure: a
    partial answer is FILLED, and the positions read afterwards show what is
    left of the larger position."""
    state = state_after_send(retcode, executes_now=True)
    return BridgeOrderState.FILLED if state is BridgeOrderState.PARTIALLY_FILLED else state


RESOLVED_STATES = frozenset(
    {
        BridgeOrderState.FILLED,
        BridgeOrderState.CANCELED,
        BridgeOrderState.REJECTED,
        BridgeOrderState.EXPIRED,
    }
)
"""The final states an operator may settle an UNKNOWN order to."""

_NO_LEASE = "no live dead-man lease: send a heartbeat first (MT5_BRIDGE_REQUIRE_LEASE)"

_AMEND_PENDING = frozenset({Mt5RetCode.PLACED, Mt5RetCode.DONE_PARTIAL})
"""Answers to a modify that accept it without saying it is applied yet."""


def _margin_fault(
    client: Mt5Client,
    *,
    side: OrderSide,
    symbol: str,
    volume: Decimal,
    price: Decimal | None,
    max_ratio: Decimal,
) -> str | None:
    """Why the margin in use plus this order's would pass ``max_ratio`` of
    the equity, or ``None``. Read in the worker command that sends; a
    failed read refuses the order. The margin in use is the terminal's: a
    resting order counts only as far as the broker reserves margin for it."""
    if price is None:
        return "margin: the order has no price to ask the margin calculator about"
    try:
        account = client.account_info()
        needed = client.calc_margin(side, symbol, volume, price).margin
    except Mt5ConnectionLost as error:
        raise _NotSent("margin unreadable: terminal connection lost") from error
    allowed = max_ratio * account.equity
    after = account.margin + needed
    if account.equity > 0 and after <= allowed:
        return None
    return (
        f"margin: {account.margin} in use and {needed} for this order exceed "
        f"max_margin_ratio {max_ratio} of equity {account.equity}"
    )


def _exposure_bound(entry: JournalEntry) -> Decimal:
    """The price the journal counts the order's exposure at now."""
    if entry.notional_price is not None:
        return entry.notional_price
    return entry.price if entry.price is not None else Decimal(0)


class _NotSent(Exception):
    """A check right before ``order_send`` failed; nothing reached the terminal."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Unset:
    """A field the caller did not send, as opposed to one sent as null."""

    def __repr__(self) -> str:
        return "UNSET"


UNSET = _Unset()


class WorkerUnavailable(Exception):
    """A command was shed (``WorkerQueueSaturated``) or the worker stopped
    before dispatch (``WorkerStopped``) — it is certain the terminal never
    saw it, unlike ``Mt5ConnectionLost``, which happens mid-flight. Raised
    (never silently swallowed) for cancel/amend/replace's cancel leg, whose
    journal entry has an existing, unrelated state that must not be
    overwritten; safe to retry, since nothing changed. ``submit_order``
    instead finalizes its own fresh RECEIVED row to REJECTED directly,
    because that row must not be left dangling."""

    def __init__(self, cause: Exception) -> None:
        super().__init__(f"worker unavailable before reaching the terminal: {cause}")


_WORKER_UNAVAILABLE = (WorkerQueueSaturated, WorkerStopped)


class ClockDriftExceeded(Exception):
    """Raised before a cancel-replace even begins (no operation row is
    journaled): a transient condition, unlike a rejected ``client_order_id``,
    so the same request can simply be retried once drift clears."""

    def __init__(self, drift_seconds: float, threshold_seconds: float) -> None:
        super().__init__(
            f"clock drift {drift_seconds:.3f}s exceeds threshold {threshold_seconds:.3f}s"
        )
        self.drift_seconds = drift_seconds
        self.threshold_seconds = threshold_seconds


def select_filling_mode(available: frozenset[FillingMode]) -> FillingMode | None:
    """Pick a filling mode the symbol actually supports (never a constant).

    Preference order is a bridge convention (RETURN suits a resting-order
    exchange venue like B3 — plan §114), applied only to whatever the
    symbol's own ``filling_modes`` advertises.
    """
    for candidate in _FILLING_MODE_PREFERENCE:
        if candidate in available:
            return candidate
    return next(iter(available), None)


@dataclass(frozen=True, slots=True)
class SubmitResult:
    entry: JournalEntry
    replayed: bool


@dataclass(frozen=True, slots=True)
class ReplaceOrderSpec:
    symbol: str
    side: OrderSide
    order_type: OrderType
    volume: Decimal
    time_in_force: TimeInForce
    price: Decimal | None = None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    expiration: int | None = None
    stop_limit_price: Decimal | None = None
    deviation: int | None = None


@dataclass(frozen=True, slots=True)
class ReplaceResult:
    outcome: ReplaceOutcome
    original: JournalEntry | None
    new: JournalEntry | None


@dataclass(frozen=True, slots=True)
class CancelAllResult:
    attempted: tuple[int, ...]
    canceled: tuple[int, ...]
    failed: tuple[int, ...]
    journal_updated: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FlattenResult:
    cancel: CancelAllResult
    """The working orders canceled before any position was closed."""
    submitted: tuple[SubmitResult, ...]
    flat: bool | None
    """The terminal reported no open position afterwards; ``None`` when it
    could not tell."""


def _hash_payload(*parts: object, **later: object) -> str:
    """``later`` holds the fields added after the first release, each hashed
    only when set: a request that does not use them hashes as it did before,
    so a retry across an upgrade is still the same payload (plan §86)."""
    extra = [f"{name}={value}" for name, value in sorted(later.items()) if value is not None]
    canonical = json.dumps([str(part) for part in parts] + extra, sort_keys=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


class OrderService:
    def __init__(
        self,
        *,
        db: BridgeDatabase,
        journal: OrderJournal,
        replace_operations: ReplaceOperationStore,
        sequence_log: SequenceLog,
        limits_guard: LimitsGuard,
        kill_switch: KillSwitch,
        worker: BridgeWorker,
        clock: Clock,
        magic: int,
        limits_state_provider: Callable[[str], LimitsState],
        clock_drift_state: ClockDriftState,
        clock_drift_threshold_seconds: float,
        metrics: Metrics,
        reconciliation_window: timedelta = _DEFAULT_RECONCILIATION_WINDOW,
        quote_max_age_seconds: float = _DEFAULT_QUOTE_MAX_AGE_SECONDS,
        terminal_watchdog_state: TerminalWatchdogState | None = None,
        position_accounting: PositionAccounting = PositionAccounting.NETTING,
        trading_day_policy: TradingDayPolicy | None = None,
        required_lease: DeadManSwitch | None = None,
        active_account: ActiveAccount | None = None,
        position_limits: PositionLimits | None = None,
    ) -> None:
        self._db = db
        self._journal = journal
        self._replace_operations = replace_operations
        self._sequence_log = sequence_log
        self._limits_guard = limits_guard
        self._kill_switch = kill_switch
        self._worker = worker
        self._clock = clock
        self._magic = magic
        self._limits_state_provider = limits_state_provider
        self._clock_drift_state = clock_drift_state
        self._clock_drift_threshold_seconds = clock_drift_threshold_seconds
        self._metrics = metrics
        self._reconciliation_window = reconciliation_window
        self._quote_max_age_seconds = quote_max_age_seconds
        self._terminal_watchdog_state = terminal_watchdog_state or TerminalWatchdogState()
        # Verified at boot (core.supervisor.verify_netting_mode): whether an
        # order names the position it closes, and whether close-by exists.
        self._position_accounting = position_accounting
        # Where the trading day starts, for max_traded_per_day (B3's own
        # day unless the composition root says otherwise).
        self._trading_day_policy = trading_day_policy or TradingDayPolicy("America/Sao_Paulo")
        # MT5_BRIDGE_REQUIRE_LEASE: an order that adds exposure needs a live
        # dead-man lease, so whatever it opens is canceled if its client dies.
        self._required_lease = required_lease
        # The login each order is journaled for (plan §114): the order rate
        # restarts with an account switch.
        self._active_account = active_account
        # None: no position limit is configured (MT5_BRIDGE_POSITION_LIMITS).
        self._position_limits = position_limits
        # Set by core.account_switch while the terminal changes account: no
        # new order may reach a terminal whose account is in flux.
        self._account_switching = False
        self._amending: set[str] = set()

    def begin_account_switch(self) -> None:
        self._account_switching = True

    def end_account_switch(self) -> None:
        self._account_switching = False

    def _drift_within_threshold(self) -> bool:
        return within_threshold(
            self._clock_drift_state.drift_seconds, self._clock_drift_threshold_seconds
        )

    @property
    def worker(self) -> BridgeWorker:
        """The worker this service submits terminal commands through.

        Exposed so an embedder (or a test using ``BridgeWorker.drain()``
        instead of a real thread) can pump it.
        """
        return self._worker

    async def _run(self, priority: CommandPriority, command: Callable[[Mt5Client], T]) -> T:
        future = self._worker.submit(priority, command)
        return await asyncio.wrap_future(future)

    def _finalize(
        self,
        client_order_id: str,
        *,
        state: BridgeOrderState,
        ticket: int | None,
        mt5_retcode: int | None,
        mt5_last_error: str | None,
        reason: str | None,
    ) -> JournalEntry:
        # Every order operation ends here (possibly several times, as in
        # cancel_all): the outcome goes on the operation's span as an event.
        trace.get_current_span().add_event(
            "mt5_bridge.order.finalized",
            {
                "mt5_bridge.order.client_order_id": client_order_id,
                "mt5_bridge.order.state": state.value,
                **({} if mt5_retcode is None else {"mt5_bridge.mt5.retcode": mt5_retcode}),
            },
        )
        return finalize_and_publish(
            db=self._db,
            journal=self._journal,
            sequence_log=self._sequence_log,
            client_order_id=client_order_id,
            state=state,
            ticket=ticket,
            mt5_retcode=mt5_retcode,
            mt5_last_error=mt5_last_error,
            reason=reason,
            now=self._clock.now_utc(),
        )

    def _reject_worker_unavailable(
        self, client_order_id: str, error: WorkerQueueSaturated | WorkerStopped
    ) -> SubmitResult:
        """A fresh RECEIVED row must not be left dangling: this command
        never reached the terminal (shed for capacity, or the worker
        stopped before dispatch), so REJECTED is certain, not a guess —
        unlike ``Mt5ConnectionLost``, which can happen mid-flight."""
        return SubmitResult(
            entry=self._finalize(
                client_order_id,
                state=BridgeOrderState.REJECTED,
                ticket=None,
                mt5_retcode=None,
                mt5_last_error=None,
                reason=f"worker unavailable before reaching the terminal: {error}",
            ),
            replayed=False,
        )

    def _reject(self, client_order_id: str, reason: str) -> SubmitResult:
        return SubmitResult(
            entry=self._finalize(
                client_order_id,
                state=BridgeOrderState.REJECTED,
                ticket=None,
                mt5_retcode=None,
                mt5_last_error=None,
                reason=reason,
            ),
            replayed=False,
        )

    def _gross_notional_fault(
        self,
        client: Mt5Client,
        *,
        client_order_id: str,
        symbol: str,
        side: OrderSide,
        volume: Decimal,
        notional: Decimal,
        position_ticket: int | None,
    ) -> str | None:
        """``max_open_notional`` over orders and positions together (plan
        §107): the journal's working orders, the terminal's positions at
        their current price, and what this order adds if it fills. Runs on
        the worker; a position whose point value is not known refuses the
        order.

        Only the volume that would add to a position counts: on a netting
        account an opposite order first reduces the symbol's net position;
        on a hedging account an order that names a position first reduces
        that one. An order that adds nothing passes whatever the total is,
        since an order that only reduces exposure is never blocked by the
        notional."""
        try:
            held = client.positions(strict=True)
        except Mt5ConnectionLost as error:
            raise _NotSent("positions unreadable: terminal connection lost") from error
        added = volume - self._volume_reduced(
            held, symbol=symbol, side=side, position_ticket=position_ticket
        )
        if added <= 0:
            return None
        in_positions = Decimal(0)
        point_values: dict[str, Decimal | None] = {}
        for position in held:
            if position.symbol not in point_values:
                info = client.symbol_info(position.symbol)
                point_values[position.symbol] = None if info is None else info.point_value
            point_value = point_values[position.symbol]
            if point_value is None:
                return f"the value of a point of {position.symbol}, held, is not known"
            in_positions += position.volume * position.price_current * point_value
        in_orders = self._limits_state_provider(client_order_id).open_notional
        adds = notional * added / volume
        cap = self._limits_guard.config.max_open_notional
        if in_orders + in_positions + adds > cap:
            return (
                f"order would exceed max_open_notional: {in_orders} in orders, "
                f"{in_positions} in positions, {in_orders + in_positions + adds} "
                f"with this order, exceeds {cap}"
            )
        return None

    def _volume_reduced(
        self,
        held: tuple[Mt5Position, ...],
        *,
        symbol: str,
        side: OrderSide,
        position_ticket: int | None,
    ) -> Decimal:
        """How much of an order on ``side`` would close held volume rather
        than add to it, if it filled."""
        if self.hedging:
            named = next((p for p in held if p.ticket == position_ticket), None)
            if named is None or named.symbol != symbol or named.side is side:
                return Decimal(0)
            return named.volume
        net = sum(
            (
                p.volume if p.side is OrderSide.BUY else -p.volume
                for p in held
                if p.symbol == symbol
            ),
            start=Decimal(0),
        )
        opposite = -net if side is OrderSide.BUY else net
        return max(opposite, Decimal(0))

    @property
    def account_id(self) -> str | None:
        """The active login, as the journal records it; ``None`` when the
        service was built without one."""
        return None if self._active_account is None else self._active_account.account_id

    def _local_now(self) -> datetime:
        return self._trading_day_policy.localize(self._clock.now_utc())

    def _lease_is_live(self) -> bool:
        lease = self._required_lease
        return lease is None or (lease.armed and not lease.is_expired(self._clock.now_ms()))

    def _deals_today(self, client: Mt5Client) -> tuple[Mt5Deal, ...]:
        """The account's deals since the trading day began, read strictly:
        a failed read refuses the order rather than count nothing."""
        now = self._clock.now_utc()
        start = self._trading_day_policy.day_start(now)
        try:
            # A minute past now: a deal stamped by a clock slightly ahead
            # still counts.
            return client.history_deals(
                int(start.timestamp()), int(now.timestamp()) + 60, strict=True
            )
        except Mt5ConnectionLost as error:
            raise _NotSent("deals unreadable: terminal connection lost") from error

    @property
    def limits_config(self) -> LimitsConfig:
        """The limits every new order is checked against (plan §107)."""
        return self._limits_guard.config

    @property
    def position_limits(self) -> PositionLimits | None:
        """The limit per root, or ``None`` when none is configured."""
        return self._position_limits

    @property
    def hedging(self) -> bool:
        return self._position_accounting is PositionAccounting.HEDGING

    async def _lookup_broker_order(self, ticket: int) -> Mt5Order | None:
        now = self._clock.now_utc()
        window_start = int((now - self._reconciliation_window).timestamp())
        now_epoch = int(now.timestamp())

        def query(client: Mt5Client) -> Mt5Order | None:
            for order in client.orders():
                if order.ticket == ticket:
                    return order
            for order in client.history_orders(window_start, now_epoch):
                if order.ticket == ticket:
                    return finished(order)
            return None

        return await self._run(CommandPriority.ORDER, query)

    async def _filled_volume(self, ticket: int) -> Decimal:
        """Sum the deals the terminal booked against ``ticket`` within the
        reconciliation window."""
        now = self._clock.now_utc()
        window_start = int((now - self._reconciliation_window).timestamp())
        now_epoch = int(now.timestamp())

        def query(client: Mt5Client) -> Decimal:
            deals = client.history_deals(window_start, now_epoch)
            return sum((d.volume for d in deals if d.order_ticket == ticket), Decimal(0))

        return await self._run(CommandPriority.ORDER, query)

    @traced(
        "mt5_bridge.order.submit",
        capture=("client_order_id", "symbol", "side", "order_type", "time_in_force"),
        prefix="mt5_bridge.order.",
    )
    async def submit_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: OrderSide,
        order_type: OrderType,
        volume: Decimal,
        time_in_force: TimeInForce,
        price: Decimal | None = None,
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
        expiration: int | None = None,
        stop_limit_price: Decimal | None = None,
        deviation: int | None = None,
        position_ticket: int | None = None,
        emergency_reduction: bool = False,
    ) -> SubmitResult:
        """Times the whole submit attempt (plan §84 submit->ack latency) and
        classifies the resulting journal state into the rejection/UNKNOWN
        counters, around ``_submit_order_impl``'s many internal outcomes --
        a thin wrapper rather than instrumenting each of that method's
        branches individually."""
        started = perf_counter()
        result = await self._submit_order_impl(
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            order_type=order_type,
            volume=volume,
            time_in_force=time_in_force,
            price=price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            expiration=expiration,
            stop_limit_price=stop_limit_price,
            deviation=deviation,
            position_ticket=position_ticket,
            emergency_reduction=emergency_reduction,
        )
        self._metrics.record_duration(
            "mt5_bridge.order.submit_ack.duration", perf_counter() - started, symbol=symbol
        )
        if result.entry.state is BridgeOrderState.REJECTED:
            self._metrics.increment(
                "mt5_bridge.order.rejected", reason=result.entry.reason or "unknown", symbol=symbol
            )
        elif result.entry.state is BridgeOrderState.UNKNOWN:
            self._metrics.increment("mt5_bridge.order.unknown", symbol=symbol)
        submit_span = trace.get_current_span()
        submit_span.set_attribute("mt5_bridge.order.state", result.entry.state.value)
        submit_span.set_attribute("mt5_bridge.order.replayed", result.replayed)
        if result.entry.state is BridgeOrderState.UNKNOWN:
            # A lost terminal response (plan §56): the one outcome that is an error.
            submit_span.set_attribute("error.type", BridgeOrderState.UNKNOWN.value)
            submit_span.set_status(trace.Status(trace.StatusCode.ERROR, "order state unknown"))
        return result

    async def _submit_order_impl(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: OrderSide,
        order_type: OrderType,
        volume: Decimal,
        time_in_force: TimeInForce,
        price: Decimal | None = None,
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
        expiration: int | None = None,
        stop_limit_price: Decimal | None = None,
        deviation: int | None = None,
        position_ticket: int | None = None,
        emergency_reduction: bool = False,
    ) -> SubmitResult:
        """``emergency_reduction`` exists for exactly one caller: ``flatten()``'s
        own closing orders (plan §107's ``EmergencyReductionPolicy``). The REST
        route never sets it (``SubmitOrderRequest`` has no such field), so an
        external client can never reach it. It:

        - bypasses the kill switch — without this, activating FLATTEN would
          immediately block the very reduction order FLATTEN exists to send,
          since ``blocks_new_orders()`` is true for every non-``NORMAL``
          kill-switch state;
        - tells ``LimitsGuard`` this order is reduce-only, so max-open-notional,
          max-daily-loss and stale-daily-loss-evidence never block it — those
          are exactly the conditions FLATTEN is likely to be reducing *because
          of*, and a reduction "capped at the reconciled position" cannot
          increase either figure by construction;
        - skips the fresh-quote requirement for an unpriced MARKET order: a
          missing or stale quote (e.g. a terminal disconnect) must not block a
          reduction either. A fresh quote, if one is available, is still used
          and persisted for exposure accounting; if none is available the
          order is recorded without a notional bound, since a reducing order
          only ever lowers exposure.

        - skips every LimitsGuard rule, clock drift, the per-symbol UNKNOWN
          block and an unknown point value: only a disconnected terminal, an
          account switch and idempotency still stop it.

        Raises ``InvalidOrderShape`` before journaling anything when a field
        does not fit the order's type (``core.order_shape``).

        ``position_ticket`` names the position the order closes or reduces.
        The position is read from the terminal and the order must fit it:
        same symbol, opposite side, at most the volume other open orders
        against it do not already close. A MARKET order that fits only
        lowers exposure, so the exposure, daily-loss, stale-evidence and
        fresh-quote rules do not block it (plan §107's emergency reduction
        policy), and neither does the kill switch in any state: a client whose
        switch latched (a dead-man expiry, an operator's halt) must still be
        able to leave its position. A resting order that fits gets no such
        relief: it may fill after the position closed some other way.
        On a hedging account the position travels with the order, which
        would otherwise open a second position.
        """
        faults = order_shape_faults(
            order_type=order_type,
            time_in_force=time_in_force,
            expiration=expiration,
            stop_limit_price=stop_limit_price,
            deviation=deviation,
        )
        if faults:
            raise InvalidOrderShape(faults)
        payload_hash = _hash_payload(
            symbol,
            side,
            order_type,
            volume,
            price,
            time_in_force,
            stop_loss,
            take_profit,
            expiration,
            stop_limit_price=stop_limit_price,
            deviation=deviation,
            position_ticket=position_ticket,
        )
        now = self._clock.now_utc()
        with self._db.transaction() as conn:
            outcome, entry = self._journal.begin_receive(
                conn,
                account=self.account_id,
                client_order_id=client_order_id,
                payload_hash=payload_hash,
                symbol=symbol,
                side=side,
                order_type=order_type,
                volume=volume,
                price=price,
                time_in_force=time_in_force,
                magic=self._magic,
                now=now,
                stop_limit_price=stop_limit_price,
                position_ticket=position_ticket,
            )
        if outcome is ReceiveOutcome.CONFLICT:
            raise IdempotencyConflict(client_order_id)
        if outcome is ReceiveOutcome.DUPLICATE_SAME_PAYLOAD:
            return SubmitResult(entry=entry, replayed=True)

        if self._account_switching:
            # Even FLATTEN's own orders: during a switch the terminal may be
            # on neither account.
            return self._reject(client_order_id, "account switch in progress")

        # Decided by the request alone, before the position is read; the order
        # must still fit the position below, or it is refused.
        closes_named_position = position_ticket is not None and order_type is OrderType.MARKET
        kill_switch_applies = not (emergency_reduction or closes_named_position)

        if kill_switch_applies and self._kill_switch.blocks_new_orders():
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.REJECTED,
                    ticket=None,
                    mt5_retcode=None,
                    mt5_last_error=None,
                    reason="kill switch engaged",
                ),
                replayed=False,
            )

        if kill_switch_applies and not self._lease_is_live():
            return self._reject(client_order_id, _NO_LEASE)

        if not self._terminal_watchdog_state.connected:
            # Never sends while the watchdog has detected a dropped terminal
            # (plan §114 UTM VM Operations) -- unconditionally, including
            # ``emergency_reduction``: a disconnected terminal cannot honor
            # any command regardless of intent.
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.REJECTED,
                    ticket=None,
                    mt5_retcode=None,
                    mt5_last_error=None,
                    reason="terminal disconnected",
                ),
                replayed=False,
            )

        # FLATTEN's own orders stop only for a disconnected terminal or an
        # account switch (plan §107): a drifting clock, an UNKNOWN order, an
        # unknown point value or any LimitsGuard rule is exactly when the
        # account may need to be flat.
        if not emergency_reduction and not self._drift_within_threshold():
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.REJECTED,
                    ticket=None,
                    mt5_retcode=None,
                    mt5_last_error=None,
                    reason=(
                        f"clock drift {self._clock_drift_state.drift_seconds:.3f}s exceeds "
                        f"threshold {self._clock_drift_threshold_seconds:.3f}s"
                    ),
                ),
                replayed=False,
            )

        if not emergency_reduction and self._journal.has_unknown_for_symbol_no_transaction(symbol):
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.REJECTED,
                    ticket=None,
                    mt5_retcode=None,
                    mt5_last_error=None,
                    reason=f"{symbol} has an unresolved UNKNOWN order; blocked until reconciled",
                ),
                replayed=False,
            )

        # Every order that does not name a position it closes is held to the
        # position limit of its root, checked in full with the send below.
        position_limits = (
            None if emergency_reduction or closes_named_position else self._position_limits
        )
        if position_limits is not None:
            size_fault = order_size_fault(position_limits, symbol=symbol, volume=volume)
            if size_fault is not None:
                return self._reject(client_order_id, size_fault)
            window = window_fault(position_limits, symbol=symbol, local=self._local_now())
            if window is not None:
                return self._reject(client_order_id, window)

        reduce_only = emergency_reduction
        claimed = Decimal(0)
        if position_ticket is not None:
            try:
                open_positions = await self._run(
                    CommandPriority.ORDER, lambda c: c.positions(strict=True)
                )
            except _WORKER_UNAVAILABLE as error:
                return self._reject_worker_unavailable(client_order_id, error)
            except Mt5ConnectionLost:
                return self._reject(
                    client_order_id, "positions unreadable: terminal connection lost"
                )
            # Other orders still in flight against the same position already
            # claim part of it: two closes sent at once must not add up to
            # more than the position, or the second one opens exposure.
            # FLATTEN closes the whole position regardless: a resting order
            # must never stand between the kill switch and flat.
            claimed = (
                Decimal(0)
                if emergency_reduction
                else sum(
                    (
                        entry.volume
                        for entry in self._journal.list_open_exposure_no_transaction()
                        if entry.position_ticket == position_ticket
                        and entry.client_order_id != client_order_id
                    ),
                    Decimal(0),
                )
            )
            fault = _closing_fault(
                open_positions,
                ticket=position_ticket,
                symbol=symbol,
                side=side,
                volume=volume,
                claimed=claimed,
            )
            if fault is not None:
                return self._reject(client_order_id, fault)
            # Only an order that executes now is known to reduce: a resting
            # one can fill after the position closed some other way, and then
            # it opens exposure. It keeps the check above but not the relief.
            reduce_only = emergency_reduction or order_type is OrderType.MARKET

        # The symbol's rules come before the exposure: the open notional is in
        # money, and a future's point is not worth one unit of the account
        # currency (WINZ26's is 0.20, WDOZ26's 10, read 2026-11-29).
        try:
            symbol_info = await self._run(CommandPriority.ORDER, lambda c: c.symbol_info(symbol))
        except _WORKER_UNAVAILABLE as error:
            return self._reject_worker_unavailable(client_order_id, error)
        if symbol_info is None:
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.REJECTED,
                    ticket=None,
                    mt5_retcode=None,
                    mt5_last_error=None,
                    reason="unknown symbol",
                ),
                replayed=False,
            )
        point_value = symbol_info.point_value
        if point_value is None and not emergency_reduction:
            return self._reject(
                client_order_id, f"the value of a point of {symbol} is not known yet"
            )
        if point_value is None:
            # FLATTEN's order lowers exposure: it is sent and counted at nothing.
            point_value = Decimal(0)
        else:
            with self._db.transaction() as conn:
                self._journal.set_point_value(
                    conn,
                    client_order_id=client_order_id,
                    point_value=point_value,
                    now=self._clock.now_utc(),
                )

        # The price the margin calculator is asked about: the one the
        # exposure is bounded by.
        margin_price: Decimal | None = None
        if order_type is OrderType.STOP_LIMIT and price is not None and stop_limit_price:
            # The stop only triggers; the order fills at the limit. The higher
            # of the two bounds the exposure either way, and is recorded so a
            # restart counts the same figure (plan rule 43).
            bound_price = max(price, stop_limit_price)
            margin_price = bound_price
            estimated_notional = volume * bound_price * point_value
            with self._db.transaction() as conn:
                self._journal.set_notional_price(
                    conn,
                    client_order_id=client_order_id,
                    notional_price=bound_price,
                    now=self._clock.now_utc(),
                )
        elif price is not None:
            margin_price = price
            estimated_notional = volume * price * point_value
        elif order_type is OrderType.MARKET:
            # A MARKET order carries no price of its own, but it is the type
            # most likely to fill immediately: LimitsGuard must see a
            # conservative bound, not zero (audit F2), or reject outright
            # when no sufficiently fresh quote exists to bound it with.
            try:
                tick = await self._run(CommandPriority.ORDER, lambda c: c.symbol_tick(symbol))
            except _WORKER_UNAVAILABLE as error:
                return self._reject_worker_unavailable(client_order_id, error)
            quote_read_at = self._clock.now_utc()
            bound = conservative_notional_price(
                tick,
                side=side,
                now=quote_read_at,
                max_age_seconds=self._quote_max_age_seconds,
                max_ahead_seconds=self._clock_drift_threshold_seconds,
            )
            if bound.price is None and not reduce_only:
                return SubmitResult(
                    entry=self._finalize(
                        client_order_id,
                        state=BridgeOrderState.REJECTED,
                        ticket=None,
                        mt5_retcode=None,
                        mt5_last_error=None,
                        reason=bound.rejection_reason,
                    ),
                    replayed=False,
                )
            if bound.price is not None:
                margin_price = bound.price
                estimated_notional = volume * bound.price * point_value
                # Persisted now, on the RECEIVED row already inserted above,
                # so a restart before this order reaches a terminal state
                # still recovers its exposure (audit F2) — regardless of what
                # the guard decides next. Done for an emergency-reduction
                # order too, whenever a fresh quote happens to be available.
                with self._db.transaction() as conn:
                    self._journal.set_notional_price(
                        conn,
                        client_order_id=client_order_id,
                        notional_price=bound.price,
                        now=self._clock.now_utc(),
                    )
            else:
                # emergency_reduction with no valid quote: recorded without a
                # notional bound rather than guessed — a reducing order only
                # ever lowers exposure, so leaving it uncounted is safe.
                estimated_notional = Decimal(0)
        else:
            estimated_notional = Decimal(0)

        decision = (
            LimitsDecision(approved=True, reasons=())
            if emergency_reduction
            else self._limits_guard.check(
                symbol=symbol,
                volume=volume,
                estimated_notional=estimated_notional,
                state=self._limits_state_provider(client_order_id),
                reduce_only=reduce_only,
            )
        )
        if not decision.approved:
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.REJECTED,
                    ticket=None,
                    mt5_retcode=None,
                    mt5_last_error=None,
                    reason="; ".join(decision.reasons),
                ),
                replayed=False,
            )

        if symbol_info.is_continuous_series:
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.REJECTED,
                    ticket=None,
                    mt5_retcode=None,
                    mt5_last_error=None,
                    reason="continuous series symbols are not tradable; use the dated contract",
                ),
                replayed=False,
            )
        if time_in_force not in symbol_info.time_in_force_modes:
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.REJECTED,
                    ticket=None,
                    mt5_retcode=None,
                    mt5_last_error=None,
                    reason=f"time in force {time_in_force.value} not supported for {symbol}",
                ),
                replayed=False,
            )
        filling_mode = select_filling_mode(symbol_info.filling_modes)
        if filling_mode is None:
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.REJECTED,
                    ticket=None,
                    mt5_retcode=None,
                    mt5_last_error=None,
                    reason="symbol advertises no supported filling mode",
                ),
                replayed=False,
            )

        intent = NewOrderIntent(
            symbol=symbol,
            side=side,
            order_type=order_type,
            volume=volume,
            price=price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            time_in_force=time_in_force,
            filling_mode=filling_mode,
            expiration=expiration,
            magic=self._magic,
            comment=derive_tag(client_order_id),
            stop_limit_price=stop_limit_price,
            deviation=deviation,
            position=position_ticket if self.hedging else None,
        )

        try:
            check_result = await self._run(CommandPriority.ORDER, lambda c: c.order_check(intent))
        except UnrecognizedRetcode as error:
            # Nothing was sent: an unrecognized pre-trade code is a rejection.
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.REJECTED,
                    ticket=None,
                    mt5_retcode=error.raw,
                    mt5_last_error=None,
                    reason=str(error),
                ),
                replayed=False,
            )
        except Mt5ConnectionLost:
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.REJECTED,
                    ticket=None,
                    mt5_retcode=None,
                    mt5_last_error="connection lost",
                    reason="pre-trade check: terminal connection lost",
                ),
                replayed=False,
            )
        except _WORKER_UNAVAILABLE as error:
            return self._reject_worker_unavailable(client_order_id, error)
        if check_result.retcode not in (Mt5RetCode.DONE, Mt5RetCode.PLACED):
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.REJECTED,
                    ticket=None,
                    mt5_retcode=int(check_result.retcode),
                    mt5_last_error=None,
                    reason=check_result.comment,
                ),
                replayed=False,
            )

        # The margin an order would add, against the equity (plan §107): an
        # order that only lowers exposure is not held to it.
        max_margin_ratio = (
            self._limits_guard.config.max_margin_ratio if kill_switch_applies else None
        )

        def send(client: Mt5Client) -> OrderSendResult:
            """The last checks and the send, in one worker command: nothing
            else reaches the terminal between them. The awaits above let a
            fill, a stop-out, FLATTEN or the kill switch happen after the
            first checks; a close that no longer fits its position would
            otherwise reverse a netting position with the reduction relief."""
            if self._account_switching:
                raise _NotSent("account switch in progress")
            if kill_switch_applies and self._kill_switch.blocks_new_orders():
                raise _NotSent("kill switch engaged")
            if kill_switch_applies and not self._lease_is_live():
                raise _NotSent(_NO_LEASE)
            if position_limits is not None:
                late = window_fault(position_limits, symbol=symbol, local=self._local_now())
                if late is not None:
                    raise _NotSent(late)
            if position_ticket is not None:
                try:
                    current = client.positions(strict=True)
                except Mt5ConnectionLost as error:
                    raise _NotSent("positions unreadable: terminal connection lost") from error
                fault = _closing_fault(
                    current,
                    ticket=position_ticket,
                    symbol=symbol,
                    side=side,
                    volume=volume,
                    claimed=claimed,
                )
                if fault is not None:
                    raise _NotSent(fault)
            if position_limits is not None:
                # The journal first, then the terminal's orders, then its
                # positions: an order that fills between two reads is then
                # counted twice, never missed.
                journaled = [
                    entry
                    for entry in self._journal.list_open_exposure_no_transaction()
                    if entry.client_order_id != client_order_id
                ]
                try:
                    resting = client.orders(strict=True)
                    held = client.positions(strict=True)
                except Mt5ConnectionLost as error:
                    raise _NotSent(
                        "orders or positions unreadable: terminal connection lost"
                    ) from error
                working = working_orders(journaled, resting)
                limit_fault = position_limit_fault(
                    position_limits,
                    symbol=symbol,
                    side=side,
                    volume=volume,
                    positions=held,
                    working=working,
                    hedging=self.hedging,
                )
                if limit_fault is not None:
                    raise _NotSent(limit_fault)
                if position_limits.caps_traded_per_day(symbol):
                    deals = self._deals_today(client)
                    turnover_fault = traded_today_fault(
                        position_limits,
                        symbol=symbol,
                        volume=volume,
                        deals_today=deals,
                        working=working,
                    )
                    if turnover_fault is not None:
                        raise _NotSent(turnover_fault)
            if not (emergency_reduction or reduce_only):
                gross_fault = self._gross_notional_fault(
                    client,
                    client_order_id=client_order_id,
                    symbol=symbol,
                    side=side,
                    volume=volume,
                    notional=estimated_notional,
                    position_ticket=position_ticket,
                )
                if gross_fault is not None:
                    raise _NotSent(gross_fault)
            if max_margin_ratio is not None:
                margin_fault = _margin_fault(
                    client,
                    side=side,
                    symbol=symbol,
                    volume=volume,
                    price=margin_price,
                    max_ratio=max_margin_ratio,
                )
                if margin_fault is not None:
                    raise _NotSent(margin_fault)
            self._journal.mark_sent(client_order_id, now=self._clock.now_utc())
            return client.order_send(intent)

        try:
            send_result = await self._run(CommandPriority.ORDER, send)
        except _NotSent as refusal:
            return self._reject(client_order_id, refusal.reason)
        except UnrecognizedRetcode as error:
            # The order may exist at the terminal: record UNKNOWN, never guess.
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.UNKNOWN,
                    ticket=None,
                    mt5_retcode=error.raw,
                    mt5_last_error=None,
                    reason=str(error),
                ),
                replayed=False,
            )
        except Mt5ConnectionLost:
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.UNKNOWN,
                    ticket=None,
                    mt5_retcode=None,
                    mt5_last_error="lost response calling order_send",
                    reason="lost response calling order_send",
                ),
                replayed=False,
            )
        except _WORKER_UNAVAILABLE as error:
            # Unlike Mt5ConnectionLost above: the command never even reached
            # the terminal, so there is no ambiguity to preserve as UNKNOWN.
            return self._reject_worker_unavailable(client_order_id, error)

        entry = self._finalize(
            client_order_id,
            state=state_after_send(
                send_result.retcode, executes_now=order_type is OrderType.MARKET
            ),
            ticket=send_result.order,
            mt5_retcode=int(send_result.retcode),
            mt5_last_error=None,
            reason=send_result.comment,
        )
        return SubmitResult(entry=entry, replayed=False)

    def resolve_order(
        self, client_order_id: str, *, state: BridgeOrderState, reason: str
    ) -> JournalEntry:
        """The operator settles an UNKNOWN order by hand, once its outcome is
        known outside the bridge (plan §56): reconciliation could not decide
        it, and until it is settled it blocks its symbol and a rearm of the
        kill switch. The bridge records what it is told; it never guesses."""
        if state not in RESOLVED_STATES:
            raise ValueError(f"{state.value} is not a final state an order can be resolved to")
        entry = self._journal.get_no_transaction(client_order_id)
        if entry is None:
            raise OrderNotFound(client_order_id)
        if entry.state is not BridgeOrderState.UNKNOWN:
            raise NotReconcilable(f"{client_order_id!r} is {entry.state.value}, not UNKNOWN")
        return self._finalize(
            client_order_id,
            state=state,
            ticket=entry.ticket,
            mt5_retcode=None,
            mt5_last_error=None,
            reason=f"resolved by the operator: {reason.strip()}",
        )

    @traced("mt5_bridge.order.reconcile", capture=("client_order_id",), prefix="mt5_bridge.order.")
    async def reconcile_order(self, client_order_id: str) -> JournalEntry:
        """Re-examine one UNKNOWN/RECEIVED entry against the terminal.

        Runs ``reconciliation.classify_unconfirmed`` over the reconciliation
        window; an unresolved entry stays UNKNOWN and keeps its symbol blocked.
        """
        entry = self._journal.get_no_transaction(client_order_id)
        if entry is None:
            raise OrderNotFound(client_order_id)
        if entry.state not in (BridgeOrderState.UNKNOWN, BridgeOrderState.RECEIVED):
            raise NotReconcilable(f"{client_order_id!r} is {entry.state.value}, not UNKNOWN")
        now = self._clock.now_utc()
        start = now - self._reconciliation_window
        start_epoch, now_epoch = int(start.timestamp()), int(now.timestamp())
        try:
            open_orders = await self._run(CommandPriority.ORDER, lambda c: c.orders())
            history = await self._run(
                CommandPriority.ORDER,
                lambda c: [finished(o) for o in c.history_orders(start_epoch, now_epoch)],
            )
            deals = await self._run(
                CommandPriority.ORDER, lambda c: c.history_deals(start_epoch, now_epoch)
            )
            # Only a close-by is decided from the positions; a strict read,
            # so a failed one is not taken for "both positions are gone".
            positions = (
                await self._run(CommandPriority.ORDER, lambda c: c.positions(strict=True))
                if entry.order_type is OrderType.CLOSE_BY
                else ()
            )
        except _WORKER_UNAVAILABLE as error:
            raise WorkerUnavailable(error) from error
        state, ticket, reason = classify_unconfirmed(
            entry,
            broker_orders=[*open_orders, *history],
            deals=deals,
            window_start=start,
            positions=positions,
        )
        return self._finalize(
            client_order_id,
            state=state,
            ticket=ticket,
            mt5_retcode=entry.mt5_retcode,
            mt5_last_error=entry.mt5_last_error,
            reason=reason,
        )

    @traced("mt5_bridge.order.cancel", capture=("client_order_id",), prefix="mt5_bridge.order.")
    async def cancel_order(self, client_order_id: str) -> JournalEntry:
        entry = self._journal.get_no_transaction(client_order_id)
        if entry is None:
            raise OrderNotFound(client_order_id)
        if entry.state in (
            BridgeOrderState.FILLED,
            BridgeOrderState.REJECTED,
            BridgeOrderState.CANCELED,
            BridgeOrderState.EXPIRED,
        ):
            return entry
        if entry.ticket is None:
            return self._finalize(
                client_order_id,
                state=BridgeOrderState.UNKNOWN,
                ticket=None,
                mt5_retcode=None,
                mt5_last_error=None,
                reason="cancel requested with no known terminal ticket",
            )

        try:
            result = await self._run(CommandPriority.ORDER, lambda c: c.cancel_order(entry.ticket))  # type: ignore[arg-type]
        except UnrecognizedRetcode as error:
            broker_order = await self._lookup_broker_order(entry.ticket)
            return self._finalize(
                client_order_id,
                state=(
                    map_terminal_state(broker_order.state)
                    if broker_order is not None
                    else BridgeOrderState.UNKNOWN
                ),
                ticket=entry.ticket,
                mt5_retcode=error.raw,
                mt5_last_error=None,
                reason=str(error),
            )
        except Mt5ConnectionLost:
            return self._finalize(
                client_order_id,
                state=BridgeOrderState.UNKNOWN,
                ticket=entry.ticket,
                mt5_retcode=None,
                mt5_last_error="lost response calling cancel_order",
                reason="lost response calling cancel_order",
            )
        except _WORKER_UNAVAILABLE as error:
            # entry.state is unchanged (the cancel never reached the
            # terminal) — safe to retry, so this is raised, not finalized.
            raise WorkerUnavailable(error) from error

        if result.retcode is Mt5RetCode.DONE:
            return self._finalize(
                client_order_id,
                state=BridgeOrderState.CANCELED,
                ticket=entry.ticket,
                mt5_retcode=int(result.retcode),
                mt5_last_error=None,
                reason=result.comment,
            )

        broker_order = await self._lookup_broker_order(entry.ticket)
        state = (
            map_terminal_state(broker_order.state)
            if broker_order is not None
            else BridgeOrderState.UNKNOWN
        )
        return self._finalize(
            client_order_id,
            state=state,
            ticket=entry.ticket,
            mt5_retcode=int(result.retcode),
            mt5_last_error=None,
            reason=result.comment,
        )

    @traced("mt5_bridge.order.amend", capture=("client_order_id",), prefix="mt5_bridge.order.")
    async def amend_order(
        self,
        client_order_id: str,
        *,
        price: Decimal | None = None,
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
        expiration: int | None = None,
        stop_limit_price: Decimal | None = None,
    ) -> JournalEntry:
        # One amend of an order at a time: each one restores the prices it
        # read if the terminal refuses, which must not undo another's.
        if client_order_id in self._amending:
            raise OrderNotAmendable(f"an amend of {client_order_id!r} is already in progress")
        self._amending.add(client_order_id)
        try:
            return await self._amend_order(
                client_order_id,
                price=price,
                stop_loss=stop_loss,
                take_profit=take_profit,
                expiration=expiration,
                stop_limit_price=stop_limit_price,
            )
        finally:
            self._amending.discard(client_order_id)

    async def _amend_order(
        self,
        client_order_id: str,
        *,
        price: Decimal | None,
        stop_loss: Decimal | None,
        take_profit: Decimal | None,
        expiration: int | None,
        stop_limit_price: Decimal | None,
    ) -> JournalEntry:
        faults = amend_shape_faults(stop_limit_price=stop_limit_price)
        if faults:
            raise InvalidOrderShape(faults)
        entry = self._journal.get_no_transaction(client_order_id)
        if entry is None:
            raise OrderNotFound(client_order_id)
        if stop_limit_price is not None and entry.order_type is not OrderType.STOP_LIMIT:
            raise InvalidOrderShape(
                (ShapeFault("stop_limit_price", "is allowed only on a STOP_LIMIT order"),)
            )
        if entry.ticket is None or entry.state is not BridgeOrderState.ACKNOWLEDGED:
            raise OrderNotAmendable(
                f"{client_order_id!r} is not in an amendable state ({entry.state})"
            )
        ticket = entry.ticket

        # The controls of a new order (plan §107): an amend that moves the
        # price is a new order at another price, and nothing changes a
        # working order while the kill switch is engaged; cancel stays open.
        self._refuse_amend_unless_clear(entry)
        moved = (
            await self._moved_exposure(entry, price=price, stop_limit_price=stop_limit_price)
            if price is not None or stop_limit_price is not None
            else None
        )
        if moved is not None:
            # Counted at the higher of the old and the new bound until the
            # terminal answers: a lost answer leaves the order UNKNOWN, and
            # then it is counted twice rather than missed (plan rule 43).
            with self._db.transaction() as conn:
                self._journal.set_notional_price(
                    conn,
                    client_order_id=client_order_id,
                    notional_price=max(moved.notional_price, _exposure_bound(entry)),
                    now=self._clock.now_utc(),
                )

        def modify(client: Mt5Client) -> OrderSendResult:
            """The last checks and the modify, in one worker command."""
            if self._account_switching:
                raise _NotSent("account switch in progress")
            if self._kill_switch.blocks_new_orders():
                raise _NotSent("kill switch engaged")
            if moved is not None:
                gross_fault = self._gross_notional_fault(
                    client,
                    client_order_id=client_order_id,
                    symbol=entry.symbol,
                    side=entry.side,
                    volume=entry.volume,
                    notional=moved.notional,
                    position_ticket=entry.position_ticket,
                )
                if gross_fault is not None:
                    raise _NotSent(gross_fault)
            return client.modify_order(
                ModifyOrderRequest(
                    ticket=ticket,
                    price=price,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    expiration=expiration,
                    stop_limit_price=stop_limit_price,
                )
            )

        try:
            result = await self._run(CommandPriority.ORDER, modify)
        except _NotSent as refusal:
            self._restore_amended_prices(entry)
            raise AmendRefused(client_order_id, refusal.reason) from refusal
        except UnrecognizedRetcode as error:
            return self._finalize_amend(
                client_order_id,
                state=BridgeOrderState.UNKNOWN,
                ticket=ticket,
                mt5_retcode=error.raw,
                mt5_last_error=None,
                reason=str(error),
            )
        except Mt5ConnectionLost:
            return self._finalize_amend(
                client_order_id,
                state=BridgeOrderState.UNKNOWN,
                ticket=ticket,
                mt5_retcode=None,
                mt5_last_error="lost response calling modify_order",
                reason="lost response calling modify_order",
            )
        except _WORKER_UNAVAILABLE as error:
            self._restore_amended_prices(entry)
            raise WorkerUnavailable(error) from error

        if moved is not None:
            if result.retcode in _AMEND_PENDING:
                # Accepted, and the exchange may apply it later: the order
                # stays counted at the higher of the two prices.
                pass
            elif result.retcode is Mt5RetCode.DONE:
                with self._db.transaction() as conn:
                    self._journal.set_prices(
                        conn,
                        client_order_id=client_order_id,
                        price=moved.price,
                        stop_limit_price=moved.stop_limit_price,
                        notional_price=moved.recorded_bound,
                        now=self._clock.now_utc(),
                    )
            else:
                self._restore_amended_prices(entry)

        return self._finalize_amend(
            client_order_id,
            state=BridgeOrderState.ACKNOWLEDGED,
            ticket=ticket,
            mt5_retcode=int(result.retcode),
            mt5_last_error=None,
            reason=result.comment,
        )

    def _finalize_amend(
        self,
        client_order_id: str,
        *,
        state: BridgeOrderState,
        ticket: int,
        mt5_retcode: int | None,
        mt5_last_error: str | None,
        reason: str | None,
    ) -> JournalEntry:
        """The amend's outcome, unless the order left ACKNOWLEDGED while the
        modify was in flight (a fill or a cancel the poller recorded): an
        amend never reopens a finished order."""
        current = self._journal.get_no_transaction(client_order_id)
        if current is not None and current.state is not BridgeOrderState.ACKNOWLEDGED:
            return current
        return self._finalize(
            client_order_id,
            state=state,
            ticket=ticket,
            mt5_retcode=mt5_retcode,
            mt5_last_error=mt5_last_error,
            reason=reason,
        )

    def _refuse_amend_unless_clear(self, entry: JournalEntry) -> None:
        """The gates of ``send`` that do not depend on the price."""
        if self._account_switching:
            raise AmendRefused(entry.client_order_id, "account switch in progress")
        if self._kill_switch.blocks_new_orders():
            raise AmendRefused(entry.client_order_id, "kill switch engaged")
        if not self._lease_is_live():
            raise AmendRefused(entry.client_order_id, _NO_LEASE)
        if self._position_limits is not None:
            window = window_fault(
                self._position_limits, symbol=entry.symbol, local=self._local_now()
            )
            if window is not None:
                raise AmendRefused(entry.client_order_id, window)
        if not self._terminal_watchdog_state.connected:
            raise Mt5ConnectionLost("terminal disconnected")
        if not self._drift_within_threshold():
            raise ClockDriftExceeded(
                self._clock_drift_state.drift_seconds, self._clock_drift_threshold_seconds
            )
        if self._journal.has_unknown_for_symbol_no_transaction(entry.symbol):
            raise AmendRefused(
                entry.client_order_id,
                f"{entry.symbol} has an unresolved UNKNOWN order; blocked until reconciled",
            )

    async def _moved_exposure(
        self,
        entry: JournalEntry,
        *,
        price: Decimal | None,
        stop_limit_price: Decimal | None,
    ) -> _MovedExposure:
        """The order at its new price, checked by LimitsGuard as a new order
        of the same volume; its old exposure is left out of the state."""
        new_price = price if price is not None else entry.price
        new_stop_limit = (
            stop_limit_price if stop_limit_price is not None else entry.stop_limit_price
        )
        if new_price is None:
            raise AmendRefused(entry.client_order_id, "the order has no price to move")
        recorded_bound = (
            max(new_price, new_stop_limit)
            if entry.order_type is OrderType.STOP_LIMIT and new_stop_limit is not None
            else None
        )
        bound = recorded_bound if recorded_bound is not None else new_price
        point_value = entry.point_value
        if point_value is None:
            try:
                symbol_info = await self._run(
                    CommandPriority.ORDER, lambda c: c.symbol_info(entry.symbol)
                )
            except _WORKER_UNAVAILABLE as error:
                raise WorkerUnavailable(error) from error
            point_value = None if symbol_info is None else symbol_info.point_value
            if point_value is not None:
                with self._db.transaction() as conn:
                    self._journal.set_point_value(
                        conn,
                        client_order_id=entry.client_order_id,
                        point_value=point_value,
                        now=self._clock.now_utc(),
                    )
        if point_value is None:
            raise AmendRefused(
                entry.client_order_id,
                f"the value of a point of {entry.symbol} is not known yet",
            )
        decision = self._limits_guard.check(
            symbol=entry.symbol,
            volume=entry.volume,
            estimated_notional=entry.volume * bound * point_value,
            state=self._limits_state_provider(entry.client_order_id),
            reduce_only=False,
        )
        if not decision.approved:
            raise AmendRefused(entry.client_order_id, "; ".join(decision.reasons))
        return _MovedExposure(
            price=new_price,
            stop_limit_price=new_stop_limit,
            recorded_bound=recorded_bound,
            notional_price=bound,
            notional=entry.volume * bound * point_value,
        )

    def _restore_amended_prices(self, entry: JournalEntry) -> None:
        """The order kept its old prices: so does its row."""
        with self._db.transaction() as conn:
            self._journal.set_prices(
                conn,
                client_order_id=entry.client_order_id,
                price=entry.price,
                stop_limit_price=entry.stop_limit_price,
                notional_price=entry.notional_price,
                now=self._clock.now_utc(),
            )

    @traced(
        "mt5_bridge.order.replace",
        capture=("operation_id", "original_client_order_id", "new_client_order_id"),
        prefix="mt5_bridge.order.",
    )
    async def replace_order(
        self,
        *,
        operation_id: str,
        original_client_order_id: str,
        new_client_order_id: str,
        new_order: ReplaceOrderSpec,
    ) -> ReplaceResult:
        if not self._drift_within_threshold():
            raise ClockDriftExceeded(
                self._clock_drift_state.drift_seconds, self._clock_drift_threshold_seconds
            )
        faults = order_shape_faults(
            order_type=new_order.order_type,
            time_in_force=new_order.time_in_force,
            expiration=new_order.expiration,
            stop_limit_price=new_order.stop_limit_price,
            deviation=new_order.deviation,
        )
        if faults:
            raise InvalidOrderShape(faults)

        payload_hash = _hash_payload(
            original_client_order_id,
            new_client_order_id,
            new_order.symbol,
            new_order.side,
            new_order.order_type,
            new_order.volume,
            new_order.price,
            new_order.time_in_force,
            new_order.stop_loss,
            new_order.take_profit,
            new_order.expiration,
            stop_limit_price=new_order.stop_limit_price,
            deviation=new_order.deviation,
        )
        now = self._clock.now_utc()
        with self._db.transaction() as conn:
            receive_outcome, operation = self._replace_operations.begin_receive(
                conn,
                operation_id=operation_id,
                original_client_order_id=original_client_order_id,
                new_client_order_id=new_client_order_id,
                payload_hash=payload_hash,
                now=now,
            )
        if receive_outcome is ReplaceReceiveOutcome.CONFLICT:
            raise IdempotencyConflict(operation_id)
        if receive_outcome is ReplaceReceiveOutcome.DUPLICATE_SAME_PAYLOAD:
            return self._replace_result_from_row(operation)

        original = self._journal.get_no_transaction(original_client_order_id)
        if original is None or original.ticket is None:
            raise OrderNotFound(original_client_order_id)

        try:
            cancel_result = await self._run(
                CommandPriority.ORDER,
                lambda c: c.cancel_order(original.ticket),  # type: ignore[arg-type]
            )
        except UnrecognizedRetcode as error:
            self._finalize(
                original_client_order_id,
                state=BridgeOrderState.UNKNOWN,
                ticket=original.ticket,
                mt5_retcode=error.raw,
                mt5_last_error=None,
                reason=str(error),
            )
            return self._set_operation_outcome(
                operation_id, ReplaceOutcome.UNKNOWN, original_client_order_id, None
            )
        except Mt5ConnectionLost:
            self._finalize(
                original_client_order_id,
                state=BridgeOrderState.UNKNOWN,
                ticket=original.ticket,
                mt5_retcode=None,
                mt5_last_error="lost response canceling the original leg",
                reason="lost response canceling the original leg",
            )
            return self._set_operation_outcome(
                operation_id, ReplaceOutcome.UNKNOWN, original_client_order_id, None
            )
        except _WORKER_UNAVAILABLE:
            # The cancel never reached the terminal: the original leg's own
            # state is left untouched (no ambiguity to resolve, unlike
            # Mt5ConnectionLost above), and only the replace operation
            # itself resolves — CANCEL_FAILED, matching "nothing changed" —
            # so a same-operation_id replay never sees a dangling PENDING
            # row (never a valid outcome to hand back, per ReplaceOutcome's
            # own docstring).
            return self._set_operation_outcome(
                operation_id, ReplaceOutcome.CANCEL_FAILED, original_client_order_id, None
            )

        if cancel_result.retcode is not Mt5RetCode.DONE:
            broker_order = await self._lookup_broker_order(original.ticket)
            state = (
                map_terminal_state(broker_order.state)
                if broker_order is not None
                else BridgeOrderState.UNKNOWN
            )
            self._finalize(
                original_client_order_id,
                state=state,
                ticket=original.ticket,
                mt5_retcode=int(cancel_result.retcode),
                mt5_last_error=None,
                reason=cancel_result.comment,
            )
            return self._set_operation_outcome(
                operation_id, ReplaceOutcome.CANCEL_FAILED, original_client_order_id, None
            )

        self._finalize(
            original_client_order_id,
            state=BridgeOrderState.CANCELED,
            ticket=original.ticket,
            mt5_retcode=int(cancel_result.retcode),
            mt5_last_error=None,
            reason="canceled for replace",
        )
        with self._db.transaction() as conn:
            self._journal.link_replacement(
                conn,
                original_client_order_id=original_client_order_id,
                new_client_order_id=new_client_order_id,
                now=self._clock.now_utc(),
            )

        # §114/§56 cancel-replace remainder: the new leg only ever asks for
        # what is still needed to reach the request's desired total — never
        # the full ``new_order.volume`` again, which would double the fill.
        # What already filled is read from the original ticket's deals: the
        # terminal's cancel result carries no dealt volume (075 demo
        # evidence), so it says nothing about fills before the cancel.
        # Unreadable fills or nothing left to buy/sell leave only the
        # cancel in place — never a guessed or zero-volume new leg.
        try:
            remaining_volume = new_order.volume - await self._filled_volume(original.ticket)
        except (Mt5ConnectionLost, *_WORKER_UNAVAILABLE):
            remaining_volume = None
        if remaining_volume is None or remaining_volume <= 0:
            return self._set_operation_outcome(
                operation_id,
                ReplaceOutcome.CANCELED_NEW_REJECTED,
                original_client_order_id,
                None,
            )

        submit_result = await self.submit_order(
            client_order_id=new_client_order_id,
            symbol=new_order.symbol,
            side=new_order.side,
            order_type=new_order.order_type,
            volume=remaining_volume,
            time_in_force=new_order.time_in_force,
            price=new_order.price,
            stop_loss=new_order.stop_loss,
            take_profit=new_order.take_profit,
            expiration=new_order.expiration,
            stop_limit_price=new_order.stop_limit_price,
            deviation=new_order.deviation,
        )
        outcome = (
            ReplaceOutcome.REPLACED
            if submit_result.entry.state
            in (
                BridgeOrderState.ACKNOWLEDGED,
                BridgeOrderState.FILLED,
                BridgeOrderState.PARTIALLY_FILLED,
            )
            else ReplaceOutcome.CANCELED_NEW_REJECTED
        )
        return self._set_operation_outcome(
            operation_id, outcome, original_client_order_id, new_client_order_id
        )

    def _set_operation_outcome(
        self,
        operation_id: str,
        outcome: ReplaceOutcome,
        original_client_order_id: str,
        new_client_order_id: str | None,
    ) -> ReplaceResult:
        now = self._clock.now_utc()
        with self._db.transaction() as conn:
            self._replace_operations.update_outcome(
                conn, operation_id=operation_id, outcome=outcome, now=now
            )
        return ReplaceResult(
            outcome=outcome,
            original=self._journal.get_no_transaction(original_client_order_id),
            new=self._journal.get_no_transaction(new_client_order_id)
            if new_client_order_id
            else None,
        )

    def _replace_result_from_row(self, operation: ReplaceOperationRow) -> ReplaceResult:
        return ReplaceResult(
            outcome=operation.outcome,
            original=self._journal.get_no_transaction(operation.original_client_order_id),
            new=self._journal.get_no_transaction(operation.new_client_order_id),
        )

    @traced("mt5_bridge.order.cancel_all")
    async def cancel_all(self) -> CancelAllResult:
        """Kill-switch CANCEL_ALL and the dead-man sweep both drive this
        (plan §107): cancel every open order at the terminal, then reconcile
        the journal so a canceled ticket is never left stuck ACKNOWLEDGED.
        Mirrors ``cancel_all_open_orders``'s own contract — a per-order
        failure is reported, never raised, so one bad order cannot stop the
        rest of the sweep.
        """
        try:
            report = await self._run(CommandPriority.ORDER, cancel_all_open_orders)
        except _WORKER_UNAVAILABLE as error:
            raise WorkerUnavailable(error) from error
        updated: list[str] = []
        canceled_tickets = set(report.canceled)
        if canceled_tickets:
            for entry in self._journal.list_open_no_transaction():
                if entry.ticket in canceled_tickets:
                    self._finalize(
                        entry.client_order_id,
                        state=BridgeOrderState.CANCELED,
                        ticket=entry.ticket,
                        mt5_retcode=None,
                        mt5_last_error=None,
                        reason="canceled by kill switch CANCEL_ALL",
                    )
                    updated.append(entry.client_order_id)
        return CancelAllResult(
            attempted=report.attempted,
            canceled=report.canceled,
            failed=report.failed,
            journal_updated=tuple(updated),
        )

    @traced("mt5_bridge.order.flatten")
    async def flatten(self, *, comment: str = "kill-switch flatten") -> FlattenResult:
        """Kill-switch FLATTEN (plan §107 EmergencyReductionPolicy): one
        closing MARKET intent per open position, capped exactly at the
        reconciled position (never rounded up, never guessed — see
        ``emergency_actions.flatten_positions``), submitted through the
        normal journaled ``submit_order`` path for auditability. Never
        promises flat by construction alone: the caller reads each
        ``SubmitResult`` for the terminal's actual confirmation. Submitted
        with ``emergency_reduction=True``: FLATTEN itself just set the switch
        to a non-``NORMAL`` state, and neither that nor an exhausted/stale
        limit or a missing quote may block the very reduction order it
        exists to send (plan §107).
        """
        # The working orders go first: one left resting could fill against
        # the flat account and open exposure again.
        canceled = await self.cancel_all()
        try:
            intents = await self._run(
                CommandPriority.ORDER,
                lambda c: flatten_positions(
                    c, magic=self._magic, comment=comment, hedging=self.hedging
                ),
            )
        except _WORKER_UNAVAILABLE as error:
            raise WorkerUnavailable(error) from error
        now = self._clock.now_utc()
        results: list[SubmitResult] = []
        for index, intent in enumerate(intents):
            result = await self.submit_order(
                client_order_id=f"flatten-{intent.symbol}-{now.timestamp():.6f}-{index}",
                symbol=intent.symbol,
                side=intent.side,
                order_type=intent.order_type,
                volume=intent.volume,
                time_in_force=intent.time_in_force,
                position_ticket=intent.position,
                emergency_reduction=True,
            )
            results.append(result)
        return FlattenResult(cancel=canceled, submitted=tuple(results), flat=await self._flat())

    async def _flat(self) -> bool | None:
        """Whether the terminal reports no open position; ``None`` when it
        cannot tell."""
        try:
            positions = await self._run(CommandPriority.ORDER, lambda c: c.positions(strict=True))
        except (Mt5ConnectionLost, *_WORKER_UNAVAILABLE):
            return None
        return not positions

    @traced(
        "mt5_bridge.position.close_by",
        capture=("client_order_id", "position_ticket", "opposite_ticket"),
        prefix="mt5_bridge.position.",
    )
    async def close_position_by(
        self, *, client_order_id: str, position_ticket: int, opposite_ticket: int
    ) -> SubmitResult:
        """Close ``position_ticket`` against ``opposite_ticket`` (hedging
        accounts, MQL5 ``TRADE_ACTION_CLOSE_BY``), journaled as one CLOSE_BY
        order for the smaller of the two volumes, idempotent by
        ``client_order_id`` like any order (plan §86).

        The two positions are checked before anything is journaled; a repeat
        of a recorded request returns the record even when the positions are
        gone. It only lowers exposure: the LimitsGuard rules that a reduction
        skips do not apply (plan §107), the kill switch still does.
        """
        if not self.hedging:
            raise CloseByUnsupported("close-by needs a hedging account; this one nets positions")
        if position_ticket == opposite_ticket:
            raise InvalidOrderShape((ShapeFault("opposite_ticket", "must name another position"),))
        payload_hash = _hash_payload(OrderType.CLOSE_BY, position_ticket, opposite_ticket)
        recorded = self._journal.get_no_transaction(client_order_id)
        if recorded is not None:
            if recorded.payload_hash != payload_hash:
                raise IdempotencyConflict(client_order_id)
            return SubmitResult(entry=recorded, replayed=True)

        try:
            open_positions = await self._run(
                CommandPriority.ORDER, lambda c: c.positions(strict=True)
            )
        except _WORKER_UNAVAILABLE as error:
            raise WorkerUnavailable(error) from error
        by_ticket = {position.ticket: position for position in open_positions}
        for ticket in (position_ticket, opposite_ticket):
            if ticket not in by_ticket:
                raise PositionNotFound(ticket)
        first, second = by_ticket[position_ticket], by_ticket[opposite_ticket]
        if first.symbol != second.symbol or first.side is second.side:
            raise PositionsNotOpposite(
                f"positions {position_ticket} and {opposite_ticket} are not opposite "
                "positions of one symbol"
            )
        symbol = first.symbol
        side = OrderSide.SELL if first.side is OrderSide.BUY else OrderSide.BUY
        volume = min(first.volume, second.volume)

        with self._db.transaction() as conn:
            outcome, entry = self._journal.begin_receive(
                conn,
                account=self.account_id,
                client_order_id=client_order_id,
                payload_hash=payload_hash,
                symbol=symbol,
                side=side,
                order_type=OrderType.CLOSE_BY,
                volume=volume,
                price=None,
                time_in_force=TimeInForce.DAY,
                magic=self._magic,
                now=self._clock.now_utc(),
                position_ticket=position_ticket,
                position_by_ticket=opposite_ticket,
            )
        if outcome is ReceiveOutcome.CONFLICT:
            raise IdempotencyConflict(client_order_id)
        if outcome is ReceiveOutcome.DUPLICATE_SAME_PAYLOAD:
            return SubmitResult(entry=entry, replayed=True)

        if self._account_switching:
            return self._reject(client_order_id, "account switch in progress")
        # A close-by only lowers exposure: the kill switch does not block it
        # in any state, as for a market close of a named position.
        if not self._terminal_watchdog_state.connected:
            return self._reject(client_order_id, "terminal disconnected")
        if not self._drift_within_threshold():
            return self._reject(
                client_order_id,
                f"clock drift {self._clock_drift_state.drift_seconds:.3f}s exceeds "
                f"threshold {self._clock_drift_threshold_seconds:.3f}s",
            )
        if self._journal.has_unknown_for_symbol_no_transaction(symbol):
            return self._reject(
                client_order_id,
                f"{symbol} has an unresolved UNKNOWN order; blocked until reconciled",
            )
        decision = self._limits_guard.check(
            symbol=symbol,
            volume=volume,
            estimated_notional=Decimal(0),
            state=self._limits_state_provider(client_order_id),
            reduce_only=True,
        )
        if not decision.approved:
            return self._reject(client_order_id, "; ".join(decision.reasons))

        try:
            symbol_info = await self._run(CommandPriority.ORDER, lambda c: c.symbol_info(symbol))
        except _WORKER_UNAVAILABLE as error:
            return self._reject_worker_unavailable(client_order_id, error)
        filling_mode = (
            select_filling_mode(symbol_info.filling_modes) if symbol_info is not None else None
        )
        intent = NewOrderIntent(
            symbol=symbol,
            side=side,
            order_type=OrderType.CLOSE_BY,
            volume=volume,
            time_in_force=TimeInForce.DAY,
            filling_mode=filling_mode or FillingMode.RETURN,
            magic=self._magic,
            comment=derive_tag(client_order_id),
            position=position_ticket,
            position_by=opposite_ticket,
        )

        def send(client: Mt5Client) -> OrderSendResult:
            """The last checks and the send in one worker command, as in
            ``submit_order``: both positions must still be there."""
            if self._account_switching:
                raise _NotSent("account switch in progress")
            try:
                tickets = {p.ticket for p in client.positions(strict=True)}
            except Mt5ConnectionLost as error:
                raise _NotSent("positions unreadable: terminal connection lost") from error
            missing = sorted({position_ticket, opposite_ticket} - tickets)
            if missing:
                raise _NotSent(f"position {missing[0]} is no longer open")
            self._journal.mark_sent(client_order_id, now=self._clock.now_utc())
            return client.order_send(intent)

        try:
            result = await self._run(CommandPriority.ORDER, send)
        except _NotSent as refusal:
            return self._reject(client_order_id, refusal.reason)
        except UnrecognizedRetcode as error:
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.UNKNOWN,
                    ticket=None,
                    mt5_retcode=error.raw,
                    mt5_last_error=None,
                    reason=str(error),
                ),
                replayed=False,
            )
        except Mt5ConnectionLost:
            return SubmitResult(
                entry=self._finalize(
                    client_order_id,
                    state=BridgeOrderState.UNKNOWN,
                    ticket=None,
                    mt5_retcode=None,
                    mt5_last_error="lost response calling order_send(close_by)",
                    reason="lost response calling order_send(close_by)",
                ),
                replayed=False,
            )
        except _WORKER_UNAVAILABLE as error:
            return self._reject_worker_unavailable(client_order_id, error)
        return SubmitResult(
            entry=self._finalize(
                client_order_id,
                state=_close_by_state(result.retcode),
                ticket=result.order,
                mt5_retcode=int(result.retcode),
                mt5_last_error=None,
                reason=result.comment,
            ),
            replayed=False,
        )

    async def get_position(self, ticket: int) -> Mt5Position:
        try:
            open_positions = await self._run(
                CommandPriority.MARKET_POLL, lambda c: c.positions(strict=True)
            )
        except _WORKER_UNAVAILABLE as error:
            raise WorkerUnavailable(error) from error
        for position in open_positions:
            if position.ticket == ticket:
                return position
        raise PositionNotFound(ticket)

    @traced("mt5_bridge.position.amend", capture=("ticket",), prefix="mt5_bridge.position.")
    async def amend_position(
        self,
        ticket: int,
        *,
        stop_loss: Decimal | None | _Unset = UNSET,
        take_profit: Decimal | None | _Unset = UNSET,
    ) -> Mt5Position:
        """Set the protections of an open position (MQL5 ``TRADE_ACTION_SLTP``).

        ``UNSET`` keeps a protection as it is; ``None`` removes it. The
        terminal replaces both at once, so the one not being changed is read
        first and sent back unchanged. Setting the values it already has is
        answered without a request. Allowed whatever the kill switch says: a
        protection never adds exposure. A refusal raises
        ``TradeRequestRejected`` with the terminal's retcode; a lost response
        raises ``Mt5ConnectionLost``, and repeating the same request is safe,
        since it states the protections, not a change to them.
        """
        position = await self.get_position(ticket)
        wanted_stop_loss = position.stop_loss if isinstance(stop_loss, _Unset) else stop_loss
        wanted_take_profit = (
            position.take_profit if isinstance(take_profit, _Unset) else take_profit
        )
        if (wanted_stop_loss, wanted_take_profit) == (position.stop_loss, position.take_profit):
            return position
        request = ModifyPositionRequest(
            ticket=ticket,
            symbol=position.symbol,
            stop_loss=wanted_stop_loss,
            take_profit=wanted_take_profit,
        )
        try:
            result = await self._run(CommandPriority.ORDER, lambda c: c.modify_position(request))
        except UnrecognizedRetcode as error:
            raise TradeRequestRejected(error.raw, str(error)) from error
        except _WORKER_UNAVAILABLE as error:
            raise WorkerUnavailable(error) from error
        if result.retcode is not Mt5RetCode.DONE:
            raise TradeRequestRejected(int(result.retcode), result.comment)
        return await self.get_position(ticket)


def _closing_fault(
    positions: tuple[Mt5Position, ...],
    *,
    ticket: int,
    symbol: str,
    side: OrderSide,
    volume: Decimal,
    claimed: Decimal = Decimal(0),
) -> str | None:
    """Why an order cannot close or reduce position ``ticket``, or ``None``.
    ``claimed`` is the volume other open orders against it already take."""
    position = next((p for p in positions if p.ticket == ticket), None)
    if position is None:
        return f"position {ticket} is not open"
    if position.symbol != symbol:
        return f"position {ticket} is on {position.symbol}, not {symbol}"
    if position.side is side:
        return f"position {ticket} is {position.side.value}; an order closing it must be opposite"
    if volume > position.volume - claimed:
        if claimed:
            return (
                f"volume {volume} exceeds the {position.volume - claimed} of position {ticket} "
                f"that other open orders ({claimed}) do not already close"
            )
        return f"volume {volume} exceeds the {position.volume} of position {ticket}"
    return None
