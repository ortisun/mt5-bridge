"""``/v1/stream``: one WebSocket endpoint, subscription-based.

Plan §114 WebSocket v1. ``executions`` is durable and resumable through
``SequenceLog``; ``ticks``/``bars``/``book``/``account``/``positions`` are
not (a gap means the client reloads through REST). ``positions`` publishes a
position when it opens, when its side, volume, open price or protections
change, and once more when it closes; a move of its current price alone is
market data, which the ``ticks`` channel carries. A plain ``subscribe`` to ``executions`` and an
explicit ``resume`` share one mechanism and differ only in the starting
cursor: subscribing starts at ``from_seq=1`` (replay everything retained),
while ``resume`` starts at the caller's own ``from_seq`` — subject to
``RESYNC_REQUIRED`` if that cursor fell outside the retained window. A
single loop alternates between reading a client message (bounded by
``poll_interval``) and polling due market/execution data, so one connection
needs no extra background task.

The subscription state and the publishing rules are not tied to the socket:
``handle_client_message`` and ``publish_once`` write to any ``MessageSink``,
and the gRPC stream (``api.grpc_api.streaming``) runs the same two functions.
"""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Protocol

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from mt5_bridge.api.run_on_worker import run_on_worker
from mt5_bridge.api.telemetry import stream_operation_span
from mt5_bridge.clock import Clock
from mt5_bridge.core.book_subscriptions import BookSubscriptions
from mt5_bridge.core.daily_loss_baseline import TradingDayPolicy
from mt5_bridge.core.envelope import (
    EXECUTIONS_CHANNEL,
    POSITIONS_CHANNEL,
    StreamEnvelope,
    StreamPeer,
    pong_to_wire,
    resync_required_to_wire,
    to_wire,
)
from mt5_bridge.core.kill_switch import KillSwitch
from mt5_bridge.core.pollers import BarPoller, BookPoller, TickPoller
from mt5_bridge.core.sequence_log import ResumeStatus, SequenceEvent, SequenceLog
from mt5_bridge.core.terminal_watchdog import TerminalWatchdogState
from mt5_bridge.core.time_normalizer import to_utc
from mt5_bridge.core.trading_phase import classify_trading_phase
from mt5_bridge.core.worker import BridgeWorker, CommandPriority
from mt5_bridge.mt5.client import Mt5Client
from mt5_bridge.mt5.models import (
    Bar,
    BookLevel,
    Mt5Position,
    SourceTimeUnit,
    Tick,
    TimeBasis,
    Timeframe,
)

DEFAULT_POLL_INTERVAL_SECONDS = 0.05
# RFC 6455 §7.4.1: 1008, a message that violates the endpoint's policy; here,
# one that is not JSON or does not match ws_messages.schema.json.
INVALID_MESSAGE_CLOSE_CODE = 1008
INVALID_CLIENT_MESSAGE = (ValueError, KeyError, TypeError, AttributeError)
SUBSCRIBE_OPERATION = "subscribe"
RESUME_OPERATION = "resume"


def _empty_symbols() -> set[str]:
    return set()


def _empty_bar_subscriptions() -> set[tuple[str, Timeframe]]:
    return set()


def _empty_local_seq() -> dict[str, int]:
    return {}


def _empty_phase_map() -> dict[str, str]:
    return {}


PositionKey = tuple[str, str, str, str | None, str | None]


def _empty_position_keys() -> dict[int, PositionKey]:
    return {}


def _empty_position_payloads() -> dict[int, dict[str, object]]:
    return {}


class MessageSink(Protocol):
    """Where a connection's messages go: a WebSocket, or the gRPC stream,
    which renders the same OCSF events as protobuf messages."""

    async def send_json(self, data: Any) -> None: ...


@dataclass
class ConnectionState:
    tick_poller: TickPoller = field(default_factory=TickPoller)
    tick_symbols: set[str] = field(default_factory=_empty_symbols)
    bar_poller: BarPoller = field(default_factory=BarPoller)
    bar_symbols: set[tuple[str, Timeframe]] = field(default_factory=_empty_bar_subscriptions)
    book_poller: BookPoller = field(default_factory=BookPoller)
    book_symbols: set[str] = field(default_factory=_empty_symbols)
    executions_subscribed: bool = False
    executions_next_seq: int = 1
    executions_operation: str = SUBSCRIBE_OPERATION
    status_subscribed: bool = False
    last_status_sent: tuple[str, bool] | None = None
    last_phase_sent: dict[str, str] = field(default_factory=_empty_phase_map)
    account_subscribed: bool = False
    last_account_sent: tuple[int, str, str, str, str] | None = None
    positions_subscribed: bool = False
    last_position_keys: dict[int, PositionKey] = field(default_factory=_empty_position_keys)
    last_position_payloads: dict[int, dict[str, object]] = field(
        default_factory=_empty_position_payloads
    )
    local_seq: dict[str, int] = field(default_factory=_empty_local_seq)
    book_subscriptions: BookSubscriptions | None = None
    """The process-wide registry this connection reports its book symbols
    to, so the terminal's depth subscription ends once nobody needs it."""

    def subscribe_book(self, symbols: set[str], *, clock: Clock) -> None:
        added = symbols - self.book_symbols
        self.book_symbols.update(added)
        if self.book_subscriptions is not None:
            for symbol in sorted(added):
                self.book_subscriptions.acquire(symbol, now=clock.now_utc())

    def unsubscribe_book(self, symbols: set[str], *, clock: Clock) -> None:
        removed = symbols & self.book_symbols
        self.book_symbols.difference_update(removed)
        if self.book_subscriptions is not None:
            for symbol in sorted(removed):
                self.book_subscriptions.release(symbol, now=clock.now_utc())

    def close(self, *, clock: Clock) -> None:
        """The connection ended: give back every book symbol it held."""
        self.unsubscribe_book(set(self.book_symbols), clock=clock)

    def next_local_seq(self, stream_id: str) -> int:
        current = self.local_seq.get(stream_id, 0) + 1
        self.local_seq[stream_id] = current
        return current


def _tick_envelope(tick: Tick, *, seq: int, clock: Clock) -> dict[str, object]:
    # source_time_msc is set only by a wall-clock decorator (mt5/terminal_time.py)
    # to the epoch the terminal actually reported; fall back to time_msc when no
    # such decorator ran, so source_time_raw never shows the converted value.
    raw_time_msc = tick.time_msc if tick.source_time_msc is None else tick.source_time_msc
    envelope = StreamEnvelope(
        channel="ticks",
        stream_id=f"ticks:{tick.symbol}",
        seq=seq,
        ts_utc=to_utc(tick.time_msc, SourceTimeUnit.MILLISECONDS),
        source_time_raw=raw_time_msc,
        source_time_unit=SourceTimeUnit.MILLISECONDS,
        time_basis=TimeBasis.EXCHANGE_REPORTED,
        received_at=clock.now_utc(),
        payload={
            "symbol": tick.symbol,
            "time_msc": tick.time_msc,
            "bid": str(tick.bid),
            "ask": str(tick.ask),
            "last": str(tick.last),
            "volume": str(tick.volume),
            "aggressor": None if tick.aggressor is None else tick.aggressor.value,
            "flags": tick.flags,
        },
    )
    return to_wire(envelope)


def _bar_envelope(bar: Bar, *, seq: int, clock: Clock) -> dict[str, object]:
    # source_time is set only by a wall-clock decorator (mt5/terminal_time.py)
    # to the epoch the terminal actually reported; fall back to time when no
    # such decorator ran, so source_time_raw never shows the converted value.
    raw_time = bar.time if bar.source_time is None else bar.source_time
    envelope = StreamEnvelope(
        channel="bars",
        stream_id=f"bars:{bar.symbol}:{bar.timeframe.value}",
        seq=seq,
        ts_utc=to_utc(bar.time, SourceTimeUnit.SECONDS),
        source_time_raw=raw_time,
        source_time_unit=SourceTimeUnit.SECONDS,
        time_basis=TimeBasis.EXCHANGE_REPORTED,
        received_at=clock.now_utc(),
        payload={
            "symbol": bar.symbol,
            "timeframe": bar.timeframe.value,
            "open": str(bar.open),
            "high": str(bar.high),
            "low": str(bar.low),
            "close": str(bar.close),
            "volume": str(bar.volume),
            "real_volume": str(bar.real_volume),
        },
    )
    return to_wire(envelope)


def _book_envelope(
    symbol: str, levels: tuple[BookLevel, ...], *, seq: int, clock: Clock
) -> dict[str, object]:
    """MT5 depth carries no source timestamp (plan §114): ``ts_utc`` is the
    instant the bridge observed the snapshot, never an exchange time."""
    now = clock.now_utc()
    envelope = StreamEnvelope(
        channel="book",
        stream_id=f"book:{symbol}",
        seq=seq,
        ts_utc=now,
        source_time_raw=int(now.timestamp() * 1000),
        source_time_unit=SourceTimeUnit.MILLISECONDS,
        time_basis=TimeBasis.BRIDGE_OBSERVED,
        received_at=now,
        payload={
            "symbol": symbol,
            "levels": [
                {"side": level.side.value, "price": str(level.price), "volume": str(level.volume)}
                for level in levels
            ],
        },
    )
    return to_wire(envelope)


def _position_payload(position: Mt5Position) -> dict[str, object]:
    return {
        "ticket": position.ticket,
        "symbol": position.symbol,
        "side": position.side.value,
        "volume": str(position.volume),
        "price_open": str(position.price_open),
        "price_current": str(position.price_current),
        "stop_loss": None if position.stop_loss is None else str(position.stop_loss),
        "take_profit": None if position.take_profit is None else str(position.take_profit),
        "swap": str(position.swap),
        "profit": str(position.profit),
        "state": "OPEN",
    }


def _position_key(position: Mt5Position) -> PositionKey:
    """What a positions message is sent for: not the current price or profit."""
    return (
        position.side.value,
        str(position.volume),
        str(position.price_open),
        None if position.stop_loss is None else str(position.stop_loss),
        None if position.take_profit is None else str(position.take_profit),
    )


def _positions_envelope(payload: dict[str, object], *, seq: int, clock: Clock) -> dict[str, object]:
    """Positions carry no source timestamp of their change: ``ts_utc`` is
    the instant the bridge observed it."""
    now = clock.now_utc()
    envelope = StreamEnvelope(
        channel=POSITIONS_CHANNEL,
        stream_id=POSITIONS_CHANNEL,
        seq=seq,
        ts_utc=now,
        source_time_raw=int(now.timestamp() * 1000),
        source_time_unit=SourceTimeUnit.MILLISECONDS,
        time_basis=TimeBasis.BRIDGE_OBSERVED,
        received_at=now,
        payload=payload,
    )
    return to_wire(envelope)


def _execution_envelope(event: SequenceEvent) -> dict[str, object]:
    """Reconstructed from a durable ``SequenceEvent``: an execution event's
    ``ts_utc`` already *is* the bridge-observed instant it was recorded at
    (plan §114: it is bridge-local bookkeeping, not an exchange timestamp)."""
    envelope = StreamEnvelope(
        channel="executions",
        stream_id="executions",
        seq=event.seq,
        ts_utc=event.ts_utc,
        source_time_raw=int(event.ts_utc.timestamp() * 1000),
        source_time_unit=SourceTimeUnit.MILLISECONDS,
        time_basis=TimeBasis.BRIDGE_OBSERVED,
        received_at=event.ts_utc,
        payload=json.loads(event.payload_json),
    )
    return to_wire(envelope)


def _status_envelope(
    *,
    kill_switch_state: str,
    terminal_connected: bool,
    symbol: str | None,
    trading_phase: str | None,
    seq: int,
    clock: Clock,
) -> dict[str, object]:
    now = clock.now_utc()
    payload: dict[str, object] = {
        "kill_switch_state": kill_switch_state,
        "terminal_connected": terminal_connected,
    }
    if symbol is not None:
        payload["symbol"] = symbol
        payload["trading_phase"] = trading_phase
    envelope = StreamEnvelope(
        channel="status",
        stream_id="status",
        seq=seq,
        ts_utc=now,
        source_time_raw=int(now.timestamp() * 1000),
        source_time_unit=SourceTimeUnit.MILLISECONDS,
        time_basis=TimeBasis.BRIDGE_OBSERVED,
        received_at=now,
        payload=payload,
    )
    return to_wire(envelope)


def _account_envelope(
    *, login: int, balance: str, equity: str, margin: str, margin_free: str, seq: int, clock: Clock
) -> dict[str, object]:
    now = clock.now_utc()
    envelope = StreamEnvelope(
        channel="account",
        stream_id="account",
        seq=seq,
        ts_utc=now,
        source_time_raw=int(now.timestamp() * 1000),
        source_time_unit=SourceTimeUnit.MILLISECONDS,
        time_basis=TimeBasis.BRIDGE_OBSERVED,
        received_at=now,
        payload={
            "login": login,
            "balance": balance,
            "equity": equity,
            "margin": margin,
            "margin_free": margin_free,
        },
    )
    return to_wire(envelope)


async def handle_client_message(
    sink: MessageSink,
    message: dict[str, Any],
    state: ConnectionState,
    *,
    peer: StreamPeer,
    clock: Clock,
) -> None:
    op = message.get("op")
    if op == "ping":
        await sink.send_json(pong_to_wire(peer, now=clock.now_utc()))
        return
    channel = message.get("channel")
    if op == "subscribe":
        if channel == "ticks":
            state.tick_symbols.update(message.get("symbols", ()))
        elif channel == "bars":
            timeframe = Timeframe(message["timeframe"])
            state.bar_symbols.update((symbol, timeframe) for symbol in message.get("symbols", ()))
        elif channel == "book":
            state.subscribe_book(set(message.get("symbols", ())), clock=clock)
        elif channel == "executions":
            state.executions_subscribed = True
            state.executions_operation = SUBSCRIBE_OPERATION
        elif channel == "status":
            state.status_subscribed = True
        elif channel == "account":
            state.account_subscribed = True
        elif channel == POSITIONS_CHANNEL:
            state.positions_subscribed = True
        return
    if op == "unsubscribe":
        if channel == "ticks":
            state.tick_symbols.difference_update(message.get("symbols", ()))
        elif channel == "bars" and "timeframe" in message:
            timeframe = Timeframe(message["timeframe"])
            state.bar_symbols.difference_update(
                (symbol, timeframe) for symbol in message.get("symbols", ())
            )
        elif channel == "book":
            state.unsubscribe_book(set(message.get("symbols", ())), clock=clock)
        elif channel == "executions":
            state.executions_subscribed = False
        elif channel == "status":
            state.status_subscribed = False
        elif channel == "account":
            state.account_subscribed = False
        elif channel == POSITIONS_CHANNEL:
            # A later subscribe starts again from a snapshot of every position.
            state.positions_subscribed = False
            state.last_position_keys.clear()
            state.last_position_payloads.clear()
        return
    if op == "resume" and channel == "executions":
        state.executions_subscribed = True
        state.executions_operation = RESUME_OPERATION
        from_seq = int(message["from_seq"])
        if from_seq < 1:
            raise ValueError("from_seq must be >= 1")
        state.executions_next_seq = from_seq
        return


async def _publish_market_data(
    sink: MessageSink, state: ConnectionState, *, worker: BridgeWorker, clock: Clock
) -> None:
    if state.tick_symbols:
        symbols = tuple(state.tick_symbols)
        ticks = await run_on_worker(
            worker, CommandPriority.MARKET_POLL, lambda c: state.tick_poller.poll_once(c, symbols)
        )
        for tick in ticks:
            stream_id = f"ticks:{tick.symbol}"
            await sink.send_json(
                _tick_envelope(tick, seq=state.next_local_seq(stream_id), clock=clock)
            )

    if state.bar_symbols:
        subscriptions = tuple(state.bar_symbols)
        bars = await run_on_worker(
            worker,
            CommandPriority.MARKET_POLL,
            lambda c: state.bar_poller.poll_once(c, subscriptions),
        )
        for bar in bars:
            stream_id = f"bars:{bar.symbol}:{bar.timeframe.value}"
            await sink.send_json(
                _bar_envelope(bar, seq=state.next_local_seq(stream_id), clock=clock)
            )

    if state.book_symbols:
        book_symbols = tuple(state.book_symbols)
        books = await run_on_worker(
            worker,
            CommandPriority.MARKET_POLL,
            lambda c: state.book_poller.poll_once(c, book_symbols),
        )
        for symbol, levels in books:
            stream_id = f"book:{symbol}"
            await sink.send_json(
                _book_envelope(symbol, levels, seq=state.next_local_seq(stream_id), clock=clock)
            )


async def _publish_executions(
    sink: MessageSink,
    state: ConnectionState,
    *,
    sequence_log: SequenceLog,
    peer: StreamPeer,
    clock: Clock,
) -> None:
    if not state.executions_subscribed:
        return
    result = sequence_log.read_from_no_transaction(
        stream="executions", from_seq=state.executions_next_seq
    )
    if result.status is ResumeStatus.RESYNC_REQUIRED:
        await sink.send_json(
            resync_required_to_wire(
                peer,
                stream_id=EXECUTIONS_CHANNEL,
                operation=state.executions_operation,
                now=clock.now_utc(),
            )
        )
        state.executions_subscribed = False
        return
    for event in result.events:
        await sink.send_json(_execution_envelope(event))
        state.executions_next_seq = event.seq + 1


async def _publish_status(
    sink: MessageSink,
    state: ConnectionState,
    *,
    kill_switch: KillSwitch,
    terminal_watchdog_state: TerminalWatchdogState,
    worker: BridgeWorker,
    trading_day_policy: TradingDayPolicy,
    auction_window: timedelta,
    clock: Clock,
) -> None:
    if not state.status_subscribed:
        return
    kill_switch_state = kill_switch.status().state.value
    terminal_connected = terminal_watchdog_state.connected
    current = (kill_switch_state, terminal_connected)
    if current != state.last_status_sent:
        await sink.send_json(
            _status_envelope(
                kill_switch_state=kill_switch_state,
                terminal_connected=terminal_connected,
                symbol=None,
                trading_phase=None,
                seq=state.next_local_seq("status"),
                clock=clock,
            )
        )
        state.last_status_sent = current

    # Trading-phase evidence (audit F4b, plan §114 "status ... publishes
    # ... trading-phase changes when detectable") for whatever symbols this
    # connection already watches through the market-data channels -- never a
    # broker-confirmed exchange phase, only this bridge's own session-window
    # approximation (core.trading_phase).
    symbols = state.tick_symbols | {symbol for symbol, _ in state.bar_symbols} | state.book_symbols
    if not symbols:
        return
    local_now = trading_day_policy.localize(clock.now_utc())

    def read_symbols(client: Mt5Client) -> dict[str, str]:
        phases: dict[str, str] = {}
        for symbol in symbols:
            info = client.symbol_info(symbol)
            if info is not None:
                phases[symbol] = classify_trading_phase(
                    info, now=local_now, auction_window=auction_window
                ).value
        return phases

    phases = await run_on_worker(worker, CommandPriority.MARKET_POLL, read_symbols)
    for symbol in sorted(phases):
        phase = phases[symbol]
        if state.last_phase_sent.get(symbol) == phase:
            continue
        await sink.send_json(
            _status_envelope(
                kill_switch_state=kill_switch_state,
                terminal_connected=terminal_connected,
                symbol=symbol,
                trading_phase=phase,
                seq=state.next_local_seq("status"),
                clock=clock,
            )
        )
        state.last_phase_sent[symbol] = phase


async def _publish_account(
    sink: MessageSink, state: ConnectionState, *, worker: BridgeWorker, clock: Clock
) -> None:
    if not state.account_subscribed:
        return
    account = await run_on_worker(worker, CommandPriority.MARKET_POLL, lambda c: c.account_info())
    # The login is part of the snapshot: an account switch publishes the
    # new account even when its figures equal the old one's.
    snapshot = (
        account.login,
        str(account.balance),
        str(account.equity),
        str(account.margin),
        str(account.margin_free),
    )
    if snapshot == state.last_account_sent:
        return
    login, balance, equity, margin, margin_free = snapshot
    await sink.send_json(
        _account_envelope(
            login=login,
            balance=balance,
            equity=equity,
            margin=margin,
            margin_free=margin_free,
            seq=state.next_local_seq("account"),
            clock=clock,
        )
    )
    state.last_account_sent = snapshot


async def _publish_positions(
    sink: MessageSink, state: ConnectionState, *, worker: BridgeWorker, clock: Clock
) -> None:
    if not state.positions_subscribed:
        return
    open_positions = await run_on_worker(
        worker, CommandPriority.MARKET_POLL, lambda c: c.positions()
    )
    current = {position.ticket: position for position in open_positions}
    for ticket in sorted(current):
        position = current[ticket]
        key = _position_key(position)
        if state.last_position_keys.get(ticket) == key:
            continue
        payload = _position_payload(position)
        await sink.send_json(
            _positions_envelope(payload, seq=state.next_local_seq(POSITIONS_CHANNEL), clock=clock)
        )
        state.last_position_keys[ticket] = key
        state.last_position_payloads[ticket] = payload
    for ticket in sorted(set(state.last_position_keys) - set(current)):
        # The last values seen while it was open, marked CLOSED.
        closed = {**state.last_position_payloads.pop(ticket), "state": "CLOSED"}
        del state.last_position_keys[ticket]
        await sink.send_json(
            _positions_envelope(closed, seq=state.next_local_seq(POSITIONS_CHANNEL), clock=clock)
        )


async def publish_once(
    sink: MessageSink,
    state: ConnectionState,
    *,
    peer: StreamPeer,
    worker: BridgeWorker,
    sequence_log: SequenceLog,
    kill_switch: KillSwitch,
    terminal_watchdog_state: TerminalWatchdogState,
    trading_day_policy: TradingDayPolicy,
    auction_window: timedelta,
    clock: Clock,
) -> None:
    """One publishing pass over everything ``state`` subscribes to."""
    await _publish_market_data(sink, state, worker=worker, clock=clock)
    await _publish_executions(sink, state, sequence_log=sequence_log, peer=peer, clock=clock)
    await _publish_status(
        sink,
        state,
        kill_switch=kill_switch,
        terminal_watchdog_state=terminal_watchdog_state,
        worker=worker,
        trading_day_policy=trading_day_policy,
        auction_window=auction_window,
        clock=clock,
    )
    await _publish_account(sink, state, worker=worker, clock=clock)
    await _publish_positions(sink, state, worker=worker, clock=clock)


async def run_stream_connection(
    websocket: WebSocket,
    *,
    account_id: Callable[[], str],
    worker: BridgeWorker,
    sequence_log: SequenceLog,
    kill_switch: KillSwitch,
    terminal_watchdog_state: TerminalWatchdogState,
    trading_day_policy: TradingDayPolicy,
    auction_window: timedelta,
    clock: Clock,
    book_subscriptions: BookSubscriptions | None = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
) -> None:
    await websocket.accept()
    state = ConnectionState(book_subscriptions=book_subscriptions)
    try:
        await _serve_connection(
            websocket,
            state,
            account_id=account_id,
            worker=worker,
            sequence_log=sequence_log,
            kill_switch=kill_switch,
            terminal_watchdog_state=terminal_watchdog_state,
            trading_day_policy=trading_day_policy,
            auction_window=auction_window,
            clock=clock,
            poll_interval=poll_interval,
        )
    finally:
        state.close(clock=clock)


async def _serve_connection(
    websocket: WebSocket,
    state: ConnectionState,
    *,
    account_id: Callable[[], str],
    worker: BridgeWorker,
    sequence_log: SequenceLog,
    kill_switch: KillSwitch,
    terminal_watchdog_state: TerminalWatchdogState,
    trading_day_policy: TradingDayPolicy,
    auction_window: timedelta,
    clock: Clock,
    poll_interval: float,
) -> None:
    client = websocket.client
    try:
        while True:
            # Read on every pass: the bound account moves with an account
            # switch (core.account_switch), and the actor of a control reply
            # names the account of the moment.
            peer = StreamPeer(
                account_id=account_id(),
                host=client.host if client is not None else None,
                port=client.port if client is not None else None,
            )
            try:
                raw = await asyncio.wait_for(websocket.receive_json(), timeout=poll_interval)
                with stream_operation_span(raw):
                    await handle_client_message(websocket, raw, state, peer=peer, clock=clock)
            except TimeoutError:
                pass
            except INVALID_CLIENT_MESSAGE:
                # The client's fault, so not the 1011 an escaping exception
                # would produce (RFC 6455 §7.4.1: 1011 is a server failure).
                await websocket.close(
                    code=INVALID_MESSAGE_CLOSE_CODE, reason="invalid client message"
                )
                return
            await publish_once(
                websocket,
                state,
                peer=peer,
                worker=worker,
                sequence_log=sequence_log,
                kill_switch=kill_switch,
                terminal_watchdog_state=terminal_watchdog_state,
                trading_day_policy=trading_day_policy,
                auction_window=auction_window,
                clock=clock,
            )
    except WebSocketDisconnect:
        return
