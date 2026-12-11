"""Position limit per contract root, in contracts, per side (plan §107).

The limit holds outside every client: a strategy with a bug, two clients on
one account, or a hedging account that opens a second position instead of
netting cannot hold more than ``max_position`` contracts of a root on one
side. A root is a futures root: it covers itself and its dated contracts.

The worst case of a side assumes every order of that side fills and none of
the other side's does. It is summed symbol by symbol, because a netting
account nets per symbol: a long on the December contract does not offset a
short on the February one. Each symbol adds its position on the side (net of
the opposite position on a netting account, never below zero) plus its
orders of that side, whether the bridge's journal or only the terminal knows
them.

Only a MARKET order that names the position it closes is left out: it is
held to that position's volume as it is sent (``order_service._closing_fault``)
and executes at once. A resting order that names a position is counted like
any other, since it can fill after the position closed some other way.
"""

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal

from mt5_bridge.core.order_journal import JournalEntry
from mt5_bridge.mt5.models import Mt5Deal, Mt5Order, Mt5Position, OrderSide, OrderType

ENV_VAR = "MT5_BRIDGE_POSITION_LIMITS"

# B3's month codes: a dated future is its root, a month code and two digits
# of the year (WINZ26, WING27, DI1F27).
_DATED_SUFFIX = re.compile(r"[FGHJKMNQUVXZ][0-9]{2}")
_ROOT = re.compile(r"[A-Z0-9]+")


def _is_dated(symbol: str, root: str) -> bool:
    return symbol.startswith(root) and bool(_DATED_SUFFIX.fullmatch(symbol[len(root) :]))


_WINDOW = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])-([01][0-9]|2[0-3]):([0-5][0-9])")


@dataclass(frozen=True, slots=True)
class TradingWindow:
    """The local times, Monday to Friday, in which an order may add
    exposure to a root. The bridge has no session evidence of its own (the
    real terminal reports every phase UNKNOWN), and no holiday calendar: a
    holiday is the client's to skip."""

    start: time
    end: time

    def __str__(self) -> str:
        return f"{self.start:%H:%M}-{self.end:%H:%M}"

    def contains(self, local: datetime) -> bool:
        return local.weekday() < 5 and self.start <= local.time() < self.end


@dataclass(frozen=True, slots=True)
class RootLimit:
    max_position: Decimal
    """Contracts on one side, positions and orders in flight together."""
    max_order: Decimal | None = None
    """Contracts in one order; ``None`` leaves only the global volume cap."""
    max_traded_per_day: Decimal | None = None
    """Contracts traded in a trading day, both sides, entries and exits,
    with the working orders counted as if they filled; ``None`` is no cap."""
    window: TradingWindow | None = None
    """When an order may add exposure; ``None`` is any time."""


@dataclass(frozen=True, slots=True)
class PositionLimits:
    roots: Mapping[str, RootLimit]

    def root_of(self, symbol: str) -> str | None:
        """The root a symbol belongs to: the root itself, or the root followed
        by a month code and two digits. Roots never overlap (``parse``)."""
        for root in self.roots:
            if symbol == root or _is_dated(symbol, root):
                return root
        return None

    def caps_traded_per_day(self, symbol: str) -> bool:
        root = self.root_of(symbol)
        return root is not None and self.roots[root].max_traded_per_day is not None


@dataclass(frozen=True, slots=True)
class WorkingOrder:
    """An order that may still fill, as the limit counts it."""

    symbol: str
    side: OrderSide
    volume: Decimal

    @classmethod
    def of_entry(cls, entry: JournalEntry) -> WorkingOrder | None:
        """``None`` for an order that cannot add: a MARKET order naming the
        position it closes, or a close-by."""
        if entry.order_type is OrderType.CLOSE_BY:
            return None
        if entry.order_type is OrderType.MARKET and entry.position_ticket is not None:
            return None
        return cls(symbol=entry.symbol, side=entry.side, volume=entry.volume)

    @classmethod
    def of_terminal(cls, order: Mt5Order) -> WorkingOrder:
        return cls(symbol=order.symbol, side=order.side, volume=order.volume_current)


def working_orders(
    journal_in_flight: Iterable[JournalEntry], terminal_open: Iterable[Mt5Order]
) -> tuple[WorkingOrder, ...]:
    """The union of what the journal still follows and what rests at the
    terminal. A journal row whose ticket rests at the terminal counts once,
    at the volume still to fill; a row with no ticket yet (RECEIVED, UNKNOWN)
    counts as journaled; an order the journal does not know (placed by hand,
    by another program, or before the database was reset) counts as the
    terminal reports it."""
    resting = {order.ticket: order for order in terminal_open}
    counted: list[WorkingOrder] = []
    for entry in journal_in_flight:
        working = WorkingOrder.of_entry(entry)
        if working is None:
            if entry.ticket is not None:
                resting.pop(entry.ticket, None)
            continue
        if entry.ticket is not None and entry.ticket in resting:
            counted.append(WorkingOrder.of_terminal(resting.pop(entry.ticket)))
        else:
            counted.append(working)
    counted.extend(WorkingOrder.of_terminal(order) for order in resting.values())
    return tuple(counted)


def worst_case(
    limits: PositionLimits,
    root: str,
    side: OrderSide,
    *,
    positions: Iterable[Mt5Position],
    working: Iterable[WorkingOrder],
    hedging: bool,
) -> Decimal:
    """Contracts of ``root`` on ``side`` if every order of that side filled."""
    by_symbol: dict[str, Decimal] = {}
    for position in positions:
        if limits.root_of(position.symbol) != root:
            continue
        if position.side is side:
            signed = position.volume
        elif hedging:
            continue  # an opposite position offsets nothing on a hedging account
        else:
            signed = -position.volume
        by_symbol[position.symbol] = by_symbol.get(position.symbol, Decimal(0)) + signed
    for order in working:
        if order.side is side and limits.root_of(order.symbol) == root:
            by_symbol[order.symbol] = by_symbol.get(order.symbol, Decimal(0)) + order.volume
    return sum((max(Decimal(0), contracts) for contracts in by_symbol.values()), Decimal(0))


def position_limit_fault(
    limits: PositionLimits,
    *,
    symbol: str,
    side: OrderSide,
    volume: Decimal,
    positions: Iterable[Mt5Position],
    working: Iterable[WorkingOrder],
    hedging: bool,
) -> str | None:
    """Why a new order would break the limit, or ``None`` when it may go.

    ``working`` must not include the order being checked. An order that does
    not raise its side's worst case always goes, so a position above the
    limit (opened outside the bridge, or before the limit was lowered) never
    traps the orders that reduce it.
    """
    root = limits.root_of(symbol)
    if root is None:
        return f"no position limit covers {symbol}"
    held = tuple(positions)
    others = tuple(working)
    this = WorkingOrder(symbol=symbol, side=side, volume=volume)
    before = worst_case(limits, root, side, positions=held, working=others, hedging=hedging)
    after = worst_case(limits, root, side, positions=held, working=(*others, this), hedging=hedging)
    limit = limits.roots[root].max_position
    if after <= limit or after <= before:
        return None
    word = "long" if side is OrderSide.BUY else "short"
    return f"position limit of {root}: worst case {word} {after} exceeds max_position {limit}"


def order_size_fault(limits: PositionLimits, *, symbol: str, volume: Decimal) -> str | None:
    """Why one order is larger than its root allows, or ``None``."""
    root = limits.root_of(symbol)
    if root is None:
        return f"no position limit covers {symbol}"
    cap = limits.roots[root].max_order
    if cap is None or volume <= cap:
        return None
    return f"order size of {root}: {volume} exceeds max_order {cap}"


def window_fault(limits: PositionLimits, *, symbol: str, local: datetime) -> str | None:
    """Why an order that adds exposure may not go now; ``local`` is the
    instant in the trading-day zone."""
    root = limits.root_of(symbol)
    window = None if root is None else limits.roots[root].window
    if root is None or window is None or window.contains(local):
        return None
    return (
        f"outside the trading window of {root}: {window} Monday to Friday, "
        f"it is {local:%a %H:%M} {local.tzname()}"
    )


def traded_today_fault(
    limits: PositionLimits,
    *,
    symbol: str,
    volume: Decimal,
    deals_today: Iterable[Mt5Deal],
    working: Iterable[WorkingOrder],
) -> str | None:
    """Why a new order would take its root past the contracts it may trade
    in the trading day, or ``None``. The day's deals count on both sides,
    entries and exits; every working order of the root counts as if it
    filled. ``working`` must not include the order being checked."""
    root = limits.root_of(symbol)
    if root is None:
        return f"no position limit covers {symbol}"
    cap = limits.roots[root].max_traded_per_day
    if cap is None:
        return None
    traded = sum(
        (deal.volume for deal in deals_today if limits.root_of(deal.symbol) == root), Decimal(0)
    )
    pending = sum(
        (order.volume for order in working if limits.root_of(order.symbol) == root), Decimal(0)
    )
    after = traded + pending + volume
    if after <= cap:
        return None
    return (
        f"traded per day of {root}: {traded} traded and {pending} working, "
        f"{after} with this order, exceeds max_traded_per_day {cap}"
    )


_LIMIT_KEYS = frozenset({"max_position", "max_order", "max_traded_per_day", "window"})


def _parse_window(root: str, value: object) -> TradingWindow:
    match = _WINDOW.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError(f'{ENV_VAR}: {root}.window must be "HH:MM-HH:MM"')
    start_h, start_m, end_h, end_m = (int(group) for group in match.groups())
    window = TradingWindow(start=time(start_h, start_m), end=time(end_h, end_m))
    if window.start >= window.end:
        raise ValueError(f"{ENV_VAR}: {root}.window must end after it starts")
    return window


def parse_position_limits(raw: str) -> PositionLimits:
    """``{"WIN": {"max_position": 2, "max_order": 1, "max_traded_per_day":
    20, "window": "09:05-17:45"}, ...}``: futures roots in upper case,
    ``max_position`` required and the others optional, each count a whole
    number of contracts above zero, the window local times in the trading-day
    zone, no root covering another."""

    def refuse(detail: str) -> ValueError:
        return ValueError(f"{ENV_VAR}: {detail}")

    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        keys = [key for key, _ in pairs]
        repeated = sorted({key for key in keys if keys.count(key) > 1})
        if repeated:
            raise refuse(f"{repeated[0]} is given twice")
        return dict(pairs)

    try:
        document = json.loads(raw, object_pairs_hook=unique)
    except json.JSONDecodeError as error:
        raise refuse(f"not JSON ({error.msg})") from error
    if not isinstance(document, dict):
        raise refuse("must be an object of roots")
    roots: dict[str, RootLimit] = {}
    for root, spec in document.items():  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(root, str) or not _ROOT.fullmatch(root):
            raise refuse(f"{root!r} is not a root in upper case")
        if (
            not isinstance(spec, dict) or "max_position" not in spec or not set(spec) <= _LIMIT_KEYS  # pyright: ignore[reportUnknownArgumentType]
        ):
            raise refuse(
                f'{root} must be {{"max_position": <contracts>}}, optionally with '
                '"max_order", "max_traded_per_day" and "window"'
            )
        values: dict[str, Decimal] = {}
        window = None
        for key, value in spec.items():  # pyright: ignore[reportUnknownVariableType]
            if key == "window":
                window = _parse_window(root, value)  # pyright: ignore[reportUnknownArgumentType]
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise refuse(f"{root}.{key} must be a whole number above zero")
            values[str(key)] = Decimal(value)  # pyright: ignore[reportUnknownArgumentType]
        roots[root] = RootLimit(
            max_position=values["max_position"],
            max_order=values.get("max_order"),
            max_traded_per_day=values.get("max_traded_per_day"),
            window=window,
        )
    for root in roots:
        for other in roots:
            if other != root and _is_dated(other, root):
                raise refuse(f"{other} is a contract of {root}; give the root once")
    return PositionLimits(roots)
