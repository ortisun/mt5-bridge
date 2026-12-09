"""Value types exchanged with the MT5 terminal contract.

These types describe what ``Mt5Client`` (client.py) returns and accepts. They
carry raw, source-declared time fields (never a pre-converted ``datetime``):
canonicalizing a raw epoch into a UTC-aware instant is ``core``'s
responsibility (``core/time_normalizer.py``), which reads the unit declared
here rather than inferring it (plan rule 30, §114 "Time").

``Tick.source_time_msc`` and ``Bar.source_time`` are set only by a
wall-clock-converting ``Mt5Client`` decorator (``mt5/terminal_time.py``'s
``ServerWallClockTerminal``) to the epoch the terminal actually reported,
before that decorator overwrites ``time_msc``/``time`` with the converted
true-UTC value. An undecorated client (``fake_client.FakeMt5Client``,
``real_client.RealMt5Client`` on a terminal proven not to need the
conversion) leaves them ``None``, so an envelope builder can tell "no
conversion happened here" from "the raw value equals the converted one."

Prices, volumes and money amounts are ``Decimal`` (plan rule 33); the single
tested boundary that turns a broker's native ``float`` into ``Decimal`` is
``real_client.py`` (Windows-only, unvalidated on this host). ``fake_client.py``
never goes through that boundary because it never holds a native float.
"""

from dataclasses import dataclass, field
from datetime import time
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum, auto


class SourceTimeUnit(StrEnum):
    """Unit a raw terminal timestamp is declared in (plan rule 30).

    The MetaTrader5 Python API documents tick times in milliseconds
    (``time_msc``) and bar/order/deal times in seconds (§116,
    https://www.mql5.com/en/docs/python_metatrader5/mt5copyratesfrom_py).
    """

    SECONDS = "seconds"
    MILLISECONDS = "milliseconds"


class TimeBasis(StrEnum):
    """What a message envelope's ``ts_utc`` represents."""

    EXCHANGE_REPORTED = "exchange_reported"
    """Parsed from a raw time field the terminal attributes to the source."""

    BRIDGE_OBSERVED = "bridge_observed"
    """No source timestamp exists; ``ts_utc`` is when the bridge observed it."""


class OrderSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(StrEnum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP = "STOP"
    STOP_LIMIT = "STOP_LIMIT"
    CLOSE_BY = "CLOSE_BY"
    """Hedging accounts only: closes one position against an opposite one of
    the same symbol (MQL5 ``TRADE_ACTION_CLOSE_BY``). Never sent through a
    plain order submission; ``OrderService.close_position_by`` builds it."""


class TimeInForce(StrEnum):
    DAY = "DAY"
    GTC = "GTC"
    IOC = "IOC"
    FOK = "FOK"
    GTD = "GTD"
    """Until ``expiration`` (MQL5 ``ORDER_TIME_SPECIFIED``)."""
    GTD_DAY = "GTD_DAY"
    """Until the end of the day ``expiration`` falls on (MQL5
    ``ORDER_TIME_SPECIFIED_DAY``)."""


class FillingMode(StrEnum):
    """Mirrors MQL5 ``ORDER_FILLING_*``. Read per symbol; never hardcoded."""

    FOK = "FOK"
    IOC = "IOC"
    RETURN = "RETURN"


class PositionAccounting(StrEnum):
    NETTING = "NETTING"
    HEDGING = "HEDGING"


class AccountTradeMode(StrEnum):
    """Mirrors MQL5 ``ACCOUNT_TRADE_MODE_*``: what kind of account the terminal is on."""

    DEMO = "DEMO"
    CONTEST = "CONTEST"
    REAL = "REAL"


class Mt5OrderState(Enum):
    """Mirrors MQL5 ``ORDER_STATE_*`` (see mql5.com/en/docs/constants).

    Members are intentionally unordered (``auto()``): only ``real_client.py``
    maps the terminal's real integer constants onto these names, and that
    mapping is unvalidated on this host. Bridge logic never depends on the
    underlying value, only on the member identity.
    """

    STARTED = auto()
    PLACED = auto()
    PARTIAL = auto()
    FILLED = auto()
    CANCELED = auto()
    REJECTED = auto()
    EXPIRED = auto()
    REQUEST_ADD = auto()
    REQUEST_MODIFY = auto()
    REQUEST_CANCEL = auto()


class DealEntry(StrEnum):
    IN = "IN"
    OUT = "OUT"
    INOUT = "INOUT"
    OUT_BY = "OUT_BY"


class BookSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class Mt5RetCode(IntEnum):
    """Subset of MQL5 ``TRADE_RETCODE_*`` used by this bridge.

    Values mirror the documented MetaTrader5 trade server return codes
    (mql5.com/en/docs/constants/errorswarnings/enum_trade_return_codes).
    Only the codes this bridge branches on are declared; an unrecognized
    real terminal code must still surface as its raw integer (never
    silently coerced), which is why callers keep the raw int alongside
    this enum wherever a real terminal is involved.
    """

    REQUOTE = 10004
    REJECT = 10006
    CANCEL = 10007
    PLACED = 10008
    DONE = 10009
    DONE_PARTIAL = 10010
    ERROR = 10011
    TIMEOUT = 10012
    INVALID = 10013
    INVALID_VOLUME = 10014
    INVALID_PRICE = 10015
    INVALID_STOPS = 10016
    TRADE_DISABLED = 10017
    MARKET_CLOSED = 10018
    NO_MONEY = 10019
    PRICE_CHANGED = 10020
    PRICE_OFF = 10021
    INVALID_EXPIRATION = 10022
    ORDER_CHANGED = 10023
    TOO_MANY_REQUESTS = 10024
    NO_CHANGES = 10025
    # Autotrading is off at the trade server or in the terminal (its "Algo
    # Trading" button): a refusal, nothing was placed. 10027 was answered by
    # the Rico demo terminal on 2026-11-29 to an order sent with the button off.
    SERVER_DISABLES_AT = 10026
    CLIENT_DISABLES_AT = 10027
    INVALID_FILL = 10030
    CONNECTION = 10031


class TickKind(StrEnum):
    """Which ticks a tick-history read returns (MQL5 ``COPY_TICKS_*``).

    ``TRADE`` ticks are deals (``COPY_TICKS_TRADE``), ``INFO`` ticks are
    changes of the best bid or ask (``COPY_TICKS_INFO``), ``ALL`` is both
    (``COPY_TICKS_ALL``).
    """

    TRADE = "TRADE"
    INFO = "INFO"
    ALL = "ALL"


class Timeframe(StrEnum):
    M1 = "M1"
    M5 = "M5"
    M15 = "M15"
    M30 = "M30"
    H1 = "H1"
    H4 = "H4"
    D1 = "D1"
    W1 = "W1"
    MN1 = "MN1"


@dataclass(frozen=True, slots=True)
class SessionWindow:
    """One trading session window declared by the broker for a symbol."""

    weekday: int
    """ISO weekday: 0 = Monday .. 6 = Sunday."""

    open_time: time
    close_time: time


@dataclass(frozen=True, slots=True)
class SymbolInfo:
    """Per-symbol trading rules, always read fresh — never hardcoded (§114)."""

    name: str
    description: str
    currency_base: str
    currency_profit: str
    currency_margin: str
    digits: int
    tick_size: Decimal
    tick_value: Decimal
    volume_min: Decimal
    volume_max: Decimal
    volume_step: Decimal
    contract_size: Decimal
    filling_modes: frozenset[FillingMode]
    time_in_force_modes: frozenset[TimeInForce]
    is_continuous_series: bool
    """True for a broker's synthetic continuous-futures series (e.g. a
    perpetual "WIN$" roll product). The bridge trades only dated contracts;
    order validation rejects submissions against a continuous series (§114
    "B3 Specifics")."""
    trading_allowed: bool
    sessions: tuple[SessionWindow, ...]

    @property
    def point_value(self) -> Decimal | None:
        """What a move of one unit of price is worth for one unit of volume, in
        the account currency: ``tick_value / tick_size``. Read from the Rico
        demo terminal on 2026-11-29: 1 for PETR4 (0.01 / 0.01), 0.20 for WINZ26
        (1.00 / 5) and 10 for WDOZ26 (5.00 / 0.5). ``contract_size`` is 1 for
        all three, so it cannot tell a future from a share. ``None`` when the
        terminal reports no tick, as before a symbol is synchronized."""
        if self.tick_size <= 0 or self.tick_value <= 0:
            return None
        return self.tick_value / self.tick_size


class TradingPhase(StrEnum):
    """Trading-phase evidence the bridge can actually derive from a symbol's
    own ``trading_allowed``/``sessions`` data (plan §114 "B3 Specifics":
    "terminal visibility of trading phases is limited"). This is a bridge-side
    approximation from session windows, never a broker-confirmed exchange
    phase; real MT5 phase qualification against B3's own auction schedule is
    external to this classification (ADR-078)."""

    CONTINUOUS = "CONTINUOUS"
    PRE_OPEN_AUCTION = "PRE_OPEN_AUCTION"
    CLOSING_AUCTION = "CLOSING_AUCTION"
    HALTED = "HALTED"
    CLOSED = "CLOSED"
    UNKNOWN = "UNKNOWN"
    """The symbol declares no session at all, so no phase can be derived: the real
    terminal client reads none (the MetaTrader5 package offers no session API), and
    a client takes the hours from its own calendar."""


class TickAggressor(StrEnum):
    """Which side took liquidity in a trade tick, as the terminal marks it
    (``TICK_FLAG_BUY`` / ``TICK_FLAG_SELL``). ``BOTH`` is a tick the
    terminal marks with the two flags at once. A broker's synthetic series
    (the continuous ``WIN$N`` of B3 brokers) marks every tick ``BUY``: there
    the mark carries no information, and only a real contract's does."""

    BUY = "BUY"
    SELL = "SELL"
    BOTH = "BOTH"


@dataclass(frozen=True, slots=True)
class Tick:
    symbol: str
    time_msc: int
    """Milliseconds since the Unix epoch, as documented for the MT5 tick
    ``time_msc`` field (§116). True UTC once any wall-clock decorator has
    run; see ``source_time_msc`` for what the terminal reported before that."""
    bid: Decimal
    ask: Decimal
    last: Decimal
    volume: Decimal
    source_time_msc: int | None = None
    """The terminal's own, unconverted epoch — set only by
    ``ServerWallClockTerminal`` (``mt5/terminal_time.py``), never inferred.
    ``None`` when no wall-clock conversion happened (module docstring)."""
    aggressor: TickAggressor | None = None
    """``None`` when the terminal marks neither side (a quote change, or a
    venue that does not report it)."""
    flags: int | None = None
    """The terminal's raw ``TICK_FLAG_*`` bitmask for this tick, unchanged:
    BID 2, ASK 4, LAST 8, VOLUME 16, BUY 32, SELL 64. It tells a deal
    (LAST) from a change of the best bid or ask when ticks are read with
    ``TickKind.ALL``. ``None`` when the source gives no flags (the fake
    terminal unless a test sets them)."""


@dataclass(frozen=True, slots=True)
class Bar:
    symbol: str
    timeframe: Timeframe
    time: int
    """Bar open time, seconds since the Unix epoch (MT5 ``copy_rates_*``
    ``time`` field, §116). True UTC once any wall-clock decorator has run;
    see ``source_time`` for what the terminal reported before that."""
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    """Tick volume: how many ticks the bar spans (MT5 ``tick_volume``)."""
    is_closed: bool
    """``copy_rates_from_pos`` position 0 is the still-forming bar. This
    bridge never trusts the raw client to have excluded it: callers must
    check this flag (plan rule 28)."""
    source_time: int | None = None
    """The terminal's own, unconverted epoch — set only by
    ``ServerWallClockTerminal`` (``mt5/terminal_time.py``), never inferred.
    ``None`` when no wall-clock conversion happened (module docstring)."""
    real_volume: Decimal = Decimal(0)
    """Exchange volume: contracts or lots traded in the bar (MT5
    ``real_volume``). Zero where the venue reports none, as on forex."""


@dataclass(frozen=True, slots=True)
class BookLevel:
    side: BookSide
    price: Decimal
    volume: Decimal


@dataclass(frozen=True, slots=True)
class AccountInfo:
    login: int
    balance: Decimal
    equity: Decimal
    margin: Decimal
    margin_free: Decimal
    currency: str
    position_accounting: PositionAccounting
    trade_allowed: bool
    server: str
    trade_mode: AccountTradeMode


@dataclass(frozen=True, slots=True)
class TerminalInfo:
    connected: bool
    algo_trading_enabled: bool
    build: int
    name: str
    company: str
    version: int | None = None
    """The terminal's version number (``MetaTrader5.version()[0]``, 500 for
    MetaTrader 5); ``None`` when the terminal did not report it."""
    build_date: str | None = None
    """The release date of the build, as the terminal reports it
    (``MetaTrader5.version()[2]``, e.g. ``'21 Nov 2026'``)."""


@dataclass(frozen=True, slots=True)
class Mt5Credentials:
    login: int
    password: str = field(repr=False)
    server: str
    path: str | None = None


@dataclass(frozen=True, slots=True)
class TerminalAttachment:
    """Attach to a terminal already logged in inside the interactive session.

    No credential crosses the bridge: the broker login stays in the terminal
    (plan §114, "broker credentials remain only in the VM"); the boot check
    then verifies which account the terminal is actually on.
    """

    path: str | None = None


@dataclass(frozen=True, slots=True)
class Mt5ErrorInfo:
    code: int
    description: str


@dataclass(frozen=True, slots=True)
class NewOrderIntent:
    """What the bridge asks the terminal to do. Never persisted verbatim as
    the idempotency payload (see ``core.order_journal``), but hashed from it.
    """

    symbol: str
    side: OrderSide
    order_type: OrderType
    volume: Decimal
    time_in_force: TimeInForce
    filling_mode: FillingMode
    magic: int
    comment: str
    price: Decimal | None = None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    expiration: int | None = None
    stop_limit_price: Decimal | None = None
    """STOP_LIMIT only: the price of the limit order placed once ``price``
    (the stop) trades (MQL5 ``stoplimit``)."""
    deviation: int | None = None
    """MARKET only: the largest distance from the requested price, in points,
    the order may fill at (MQL5 ``deviation``). Exchange execution ignores it."""
    position: int | None = None
    """Hedging accounts: the position this order reduces or closes (MQL5
    ``position``). ``None`` opens a new position."""
    position_by: int | None = None
    """CLOSE_BY only: the opposite position ``position`` is closed against
    (MQL5 ``position_by``)."""


@dataclass(frozen=True, slots=True)
class ModifyOrderRequest:
    ticket: int
    price: Decimal | None = None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    expiration: int | None = None
    stop_limit_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class MarginEstimate:
    """``order_calc_margin``: the margin one hypothetical order would need,
    in the account currency. Nothing is sent and nothing is reserved."""

    margin: Decimal
    currency: str


@dataclass(frozen=True, slots=True)
class ProfitEstimate:
    """``order_calc_profit``: the profit (negative: the loss) of one
    hypothetical trade from ``price_open`` to ``price_close``, in the account
    currency, before commission and swap."""

    profit: Decimal
    currency: str


@dataclass(frozen=True, slots=True)
class ModifyPositionRequest:
    """MQL5 ``TRADE_ACTION_SLTP``: the protections a position keeps. The
    terminal replaces both at once, so ``None`` means "no stop loss" (or "no
    take profit"), never "leave it as it is"."""

    ticket: int
    symbol: str
    stop_loss: Decimal | None
    take_profit: Decimal | None


@dataclass(frozen=True, slots=True)
class OrderCheckResult:
    retcode: Mt5RetCode
    comment: str
    balance: Decimal
    equity: Decimal
    margin: Decimal
    margin_free: Decimal


@dataclass(frozen=True, slots=True)
class OrderSendResult:
    retcode: Mt5RetCode
    order: int | None
    deal: int | None
    volume: Decimal
    price: Decimal
    comment: str


@dataclass(frozen=True, slots=True)
class Mt5Order:
    ticket: int
    symbol: str
    side: OrderSide
    order_type: OrderType
    state: Mt5OrderState
    volume_initial: Decimal
    volume_current: Decimal
    price_open: Decimal
    stop_loss: Decimal | None
    take_profit: Decimal | None
    time_setup: int
    time_expiration: int | None
    magic: int
    comment: str
    time_in_force: TimeInForce
    filling_mode: FillingMode
    stop_limit_price: Decimal | None = None
    position_ticket: int | None = None
    """The position this order opened, changed or closed (MQL5
    ``ORDER_POSITION_ID``); ``None`` before it dealt."""


@dataclass(frozen=True, slots=True)
class Mt5Position:
    ticket: int
    symbol: str
    side: OrderSide
    volume: Decimal
    price_open: Decimal
    price_current: Decimal
    swap: Decimal
    profit: Decimal
    time_open: int
    magic: int
    comment: str
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Mt5Deal:
    ticket: int
    order_ticket: int
    symbol: str
    side: OrderSide
    entry: DealEntry
    volume: Decimal
    price: Decimal
    commission: Decimal
    swap: Decimal
    profit: Decimal
    time_msc: int
    magic: int
    comment: str
    position_ticket: int | None = None
    """The position the deal opened, changed or closed (MQL5
    ``DEAL_POSITION_ID``)."""


__all__ = [
    "AccountInfo",
    "Bar",
    "BookLevel",
    "BookSide",
    "DealEntry",
    "FillingMode",
    "Mt5Credentials",
    "Mt5Deal",
    "MarginEstimate",
    "Mt5ErrorInfo",
    "Mt5Order",
    "Mt5OrderState",
    "Mt5Position",
    "Mt5RetCode",
    "ModifyOrderRequest",
    "ModifyPositionRequest",
    "NewOrderIntent",
    "OrderCheckResult",
    "OrderSendResult",
    "OrderSide",
    "OrderType",
    "PositionAccounting",
    "ProfitEstimate",
    "SessionWindow",
    "SourceTimeUnit",
    "SymbolInfo",
    "Tick",
    "TickKind",
    "Timeframe",
    "TimeBasis",
    "TimeInForce",
    "TerminalInfo",
]
