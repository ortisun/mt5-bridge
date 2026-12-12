"""Composition root: reads the environment, wires every dependency, serves.

Run with ``python -m mt5_bridge.main``. Every setting comes from the
environment, the optional terminal credentials included
(ADR-079, ``mt5_bridge.secrets``). Nothing here hardcodes an account, a secret,
or a symbol list meant for production. ``MT5_BRIDGE_CLIENT_BACKEND``
selects ``fake`` (default; local development/demo only) or ``real``
(Windows-only, requires ``mt5.real_client``; attaches to the logged-in
terminal unless explicit credentials are set, see ``resolve_terminal_connection``).
"""

import dataclasses
import logging
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from mt5_bridge.accounts import (
    AccountCatalogue,
    ActiveAccount,
    SecretRegistry,
    StoreAccountCatalogue,
)
from mt5_bridge.api.app import create_app
from mt5_bridge.api.app_state import AppState, HealthState
from mt5_bridge.api.audit import AuditLog
from mt5_bridge.api.grpc_api.server import GrpcServeOptions
from mt5_bridge.clock import Clock, SystemClock
from mt5_bridge.core import ocsf
from mt5_bridge.core.account_switch import AccountSwitcher, ActiveAccountStore
from mt5_bridge.core.book_subscriptions import BookSubscriptions
from mt5_bridge.core.clock_drift import ClockDriftState
from mt5_bridge.core.daily_loss_baseline import DailyLossBaseline, TradingDayPolicy
from mt5_bridge.core.daily_loss_latch import DailyLossLatch
from mt5_bridge.core.database import BridgeDatabase
from mt5_bridge.core.dead_man_switch import DeadManLeaseStore, DeadManSwitch
from mt5_bridge.core.kill_switch import KillSwitch
from mt5_bridge.core.limits_guard import LimitsConfig, LimitsGuard
from mt5_bridge.core.limits_state_provider import AccountEquityTracker, compute_limits_state
from mt5_bridge.core.log_formatting import JsonLogFormatter
from mt5_bridge.core.log_redaction import collect_bridge_secrets
from mt5_bridge.core.metrics import register_state_gauges
from mt5_bridge.core.observability import Observability, configure_observability
from mt5_bridge.core.order_journal import OrderJournal
from mt5_bridge.core.order_service import OrderService
from mt5_bridge.core.pollers import ExecutionPoller
from mt5_bridge.core.position_limits import ENV_VAR as POSITION_LIMITS_ENV_VAR
from mt5_bridge.core.position_limits import PositionLimits, parse_position_limits
from mt5_bridge.core.reconciliation import reconcile_on_boot
from mt5_bridge.core.replace_operations import ReplaceOperationStore
from mt5_bridge.core.sequence_log import SequenceLog
from mt5_bridge.core.supervisor import verify_account_binding, verify_netting_mode
from mt5_bridge.core.terminal_watchdog import TerminalReconnect, TerminalWatchdogState
from mt5_bridge.core.worker import BridgeWorker
from mt5_bridge.mt5.client import Mt5Client
from mt5_bridge.mt5.fake_client import FakeMt5Client
from mt5_bridge.mt5.models import (
    AccountInfo,
    AccountTradeMode,
    FillingMode,
    Mt5Credentials,
    PositionAccounting,
    SessionWindow,
    SymbolInfo,
    TerminalAttachment,
    TimeInForce,
)
from mt5_bridge.mt5.terminal_time import ServerWallClock, ServerWallClockTerminal
from mt5_bridge.openbao import OpenBaoClient, OpenBaoSecretReader, OpenBaoSettings
from mt5_bridge.secrets import EnvironmentSecretReader, SecretReader, terminal_credentials
from mt5_bridge.settings import BridgeSettings

logger = logging.getLogger("mt5_bridge")


@dataclass(frozen=True, slots=True)
class BootResult:
    state: AppState
    reconciled_resolved: tuple[str, ...]
    reconciled_unknown: tuple[str, ...]
    log_secrets: frozenset[str]
    """Every literal secret value this boot resolved — the raw material for
    ``core.log_redaction.install`` (plan §84); collected here, where every
    value is already in scope, rather than re-resolved in ``main()``."""


def _demo_symbols() -> tuple[SymbolInfo, ...]:
    """Seed data for the ``fake`` backend only — never used once
    ``MT5_BRIDGE_CLIENT_BACKEND=real``, where every rule comes from the
    terminal instead (plan §114: filling mode/validity read per symbol)."""
    sessions = tuple(
        SessionWindow(weekday=day, open_time=time(10, 0), close_time=time(17, 0))
        for day in range(5)
    )
    return (
        SymbolInfo(
            name="WINZ25",
            description="Mini index futures (local demo data)",
            currency_base="BRL",
            currency_profit="BRL",
            currency_margin="BRL",
            digits=0,
            tick_size=Decimal(5),
            tick_value=Decimal("1.00"),
            volume_min=Decimal(1),
            volume_max=Decimal(20),
            volume_step=Decimal(1),
            contract_size=Decimal(1),
            filling_modes=frozenset({FillingMode.RETURN}),
            time_in_force_modes=frozenset({TimeInForce.DAY}),
            is_continuous_series=False,
            trading_allowed=True,
            sessions=sessions,
        ),
    )


def _demo_account() -> AccountInfo:
    return AccountInfo(
        login=0,
        balance=Decimal(0),
        equity=Decimal(0),
        margin=Decimal(0),
        margin_free=Decimal(0),
        currency="BRL",
        position_accounting=PositionAccounting.NETTING,
        trade_allowed=False,
        server="demo",
        trade_mode=AccountTradeMode.DEMO,
    )


def resolve_terminal_connection(
    env: Mapping[str, str], secrets: SecretReader
) -> Mt5Credentials | TerminalAttachment:
    """Explicit login when the terminal secret is set, otherwise attach.

    Attaching to the terminal already logged in (plan §114: credentials stay
    in the VM terminal) requires ``MT5_BRIDGE_EXPECTED_LOGIN`` and
    ``MT5_BRIDGE_EXPECTED_SERVER`` so boot can prove which account it
    attached to; a partial credential secret is refused.
    """
    path = env.get("MT5_BRIDGE_TERMINAL_PATH")
    credentials = terminal_credentials(secrets)
    if credentials is not None:
        login, password, server = (credentials.get(k) for k in ("login", "password", "server"))
        if not (login and password and server):
            raise RuntimeError("the terminal secret must define login, password and server")
        return Mt5Credentials(login=int(login), password=password, server=server, path=path)
    for name in ("MT5_BRIDGE_EXPECTED_LOGIN", "MT5_BRIDGE_EXPECTED_SERVER"):
        if not env.get(name):
            raise RuntimeError(f"attaching to the logged-in terminal requires {name}")
    return TerminalAttachment(path=path)


def _resolve_terminal_password(env: Mapping[str, str], reader: SecretReader) -> str | None:
    """The terminal password, only when this boot would actually use one —
    the ``fake`` backend and terminal-attach mode never hold a real one, and
    ``resolve_terminal_connection`` already validated the ``real`` backend's
    credential shape (or refused boot) by the time this runs."""
    if env.get("MT5_BRIDGE_CLIENT_BACKEND", "fake") != "real":
        return None
    credentials = terminal_credentials(reader)
    return credentials.get("password") if credentials else None


def build_mt5_client(*, env: Mapping[str, str], clock: Clock, secrets: SecretReader) -> Mt5Client:
    """Build and connect the terminal client; apply a declared server time zone.

    ``MT5_BRIDGE_TERMINAL_TIME_ZONE`` names the IANA zone whose wall clock the
    terminal reports as epochs (a proven deviation, ``mt5.terminal_time``);
    unset keeps the documented UTC contract.
    """
    return _wall_clock(env, _build_terminal_client(env=env, clock=clock, secrets=secrets))


def terminal_reconnect_for(env: Mapping[str, str], secrets: SecretReader) -> TerminalReconnect:
    """The same ``connect``/``attach`` procedure ``_build_terminal_client``
    used at boot, re-runnable against the *existing* client instance by the
    watchdog (plan §114 UTM VM Operations) -- never a fresh
    ``RealMt5Client()``/``FakeMt5Client()``, only re-establishing the session
    on the one the worker thread already holds."""
    backend = env.get("MT5_BRIDGE_CLIENT_BACKEND", "fake")
    if backend != "real":
        demo_credentials = Mt5Credentials(login=0, password="", server="demo")
        return lambda client: client.connect(demo_credentials)
    connection = resolve_terminal_connection(env, secrets)
    if isinstance(connection, Mt5Credentials):
        return lambda client: client.connect(connection)
    return lambda client: client.attach(connection)


def _catalogue_reconnect(active: ActiveAccount) -> TerminalReconnect:
    """The watchdog logs back in to whichever account is active at the time
    of the drop, not the one boot started with (``core.account_switch``)."""

    def reconnect(client: Mt5Client) -> None:
        credentials = active.credentials
        if credentials is None:  # pragma: no cover - a catalogue binding always has them
            raise RuntimeError("the active catalogue account has no credentials")
        client.connect(credentials)

    return reconnect


def _build_terminal_client(
    *, env: Mapping[str, str], clock: Clock, secrets: SecretReader
) -> Mt5Client:
    """Build and connect the terminal client per ``MT5_BRIDGE_CLIENT_BACKEND``."""
    backend = env.get("MT5_BRIDGE_CLIENT_BACKEND", "fake")
    if backend == "real":
        if sys.platform != "win32":
            raise RuntimeError(
                "MT5_BRIDGE_CLIENT_BACKEND=real requires Windows (sys.platform == 'win32')"
            )
        from mt5_bridge.mt5.real_client import RealMt5Client  # noqa: PLC0415 - Windows-only import

        client: Mt5Client = RealMt5Client()
        connection = resolve_terminal_connection(env, secrets)
        if isinstance(connection, Mt5Credentials):
            client.connect(connection)
        else:
            client.attach(connection)
        return client
    if backend == "fake":
        logger.warning(
            "MT5_BRIDGE_CLIENT_BACKEND=fake: local development/demo data only, never production"
        )
        fake = FakeMt5Client(symbols=_demo_symbols(), account=_demo_account(), clock=clock)
        fake.connect(Mt5Credentials(login=0, password="", server="demo"))
        return fake
    raise ValueError(f"unknown MT5_BRIDGE_CLIENT_BACKEND={backend!r}")


@dataclass(frozen=True, slots=True)
class ServeOptions:
    host: str
    port: int
    certfile: str | None
    keyfile: str | None


def serve_options(env: Mapping[str, str]) -> ServeOptions:
    """Plain HTTP by default; TLS is optional for any host, never mandatory
    (2026-09-29 user decision) -- setting both `MT5_BRIDGE_TLS_CERTFILE` and
    `MT5_BRIDGE_TLS_KEYFILE` serves TLS regardless of `MT5_BRIDGE_HOST`.

    In the VM the bridge may bind the VM address with a certificate the host
    pins (plan §114) or plain HTTP, an operator choice; switching a running
    deployment requires redeploying the bridge (docs/runbook.md).
    """
    host = env.get("MT5_BRIDGE_HOST", "127.0.0.1")
    port = int(env.get("MT5_BRIDGE_PORT", "8765"))
    certfile = env.get("MT5_BRIDGE_TLS_CERTFILE") or None
    keyfile = env.get("MT5_BRIDGE_TLS_KEYFILE") or None
    if (certfile is None) != (keyfile is None):
        raise RuntimeError("MT5_BRIDGE_TLS_CERTFILE and MT5_BRIDGE_TLS_KEYFILE must be set both")
    return ServeOptions(host=host, port=port, certfile=certfile, keyfile=keyfile)


def grpc_serve_options(env: Mapping[str, str], http: ServeOptions) -> GrpcServeOptions | None:
    """The gRPC listener, served only when ``MT5_BRIDGE_GRPC_PORT`` is set.

    It binds ``MT5_BRIDGE_GRPC_HOST`` (the HTTP host when unset) and uses the
    HTTP listener's certificate pair, so one deployment is either all TLS or
    all plain.
    """
    raw_port = env.get("MT5_BRIDGE_GRPC_PORT")
    if not raw_port:
        return None
    port = int(raw_port)
    if not 0 < port < 65536:
        raise RuntimeError(f"MT5_BRIDGE_GRPC_PORT must be a port number, not {raw_port!r}")
    if port == http.port:
        raise RuntimeError("MT5_BRIDGE_GRPC_PORT must differ from MT5_BRIDGE_PORT")
    return GrpcServeOptions(
        host=env.get("MT5_BRIDGE_GRPC_HOST") or http.host,
        port=port,
        certfile=http.certfile,
        keyfile=http.keyfile,
    )


LIMIT_ENV_VARS = (
    "MT5_BRIDGE_SYMBOL_ALLOWLIST",
    "MT5_BRIDGE_MAX_VOLUME_PER_ORDER",
    "MT5_BRIDGE_MAX_ORDERS_PER_MINUTE",
    "MT5_BRIDGE_MAX_OPEN_NOTIONAL",
    "MT5_BRIDGE_MAX_DAILY_LOSS",
    "MT5_BRIDGE_MAX_MARGIN_RATIO",
    POSITION_LIMITS_ENV_VAR,
)
"""The limits a ``live`` bridge refuses to start without (plan §107)."""


@dataclass(frozen=True, slots=True)
class LoadedLimits:
    config: LimitsConfig
    position_limits: PositionLimits | None


def _above_zero(env: Mapping[str, str], name: str, default: str) -> Decimal:
    raw = env.get(name, "").strip() or default
    try:
        value = Decimal(raw)
    except InvalidOperation as error:
        raise ValueError(f"{name} must be a number above zero, not {raw!r}") from error
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{name} must be a number above zero, not {raw!r}")
    return value


def _load_limits_config(env: Mapping[str, str]) -> LimitsConfig:
    allowlist_raw = env.get("MT5_BRIDGE_SYMBOL_ALLOWLIST")
    allowlist = (
        frozenset(s.strip() for s in allowlist_raw.split(",") if s.strip())
        if allowlist_raw
        else None
    )
    orders_per_minute = _above_zero(env, "MT5_BRIDGE_MAX_ORDERS_PER_MINUTE", "20")
    if orders_per_minute != orders_per_minute.to_integral_value():
        raise ValueError(
            f"MT5_BRIDGE_MAX_ORDERS_PER_MINUTE must be a whole number, not {orders_per_minute}"
        )
    return LimitsConfig(
        symbol_allowlist=allowlist,
        max_volume_per_order=_above_zero(env, "MT5_BRIDGE_MAX_VOLUME_PER_ORDER", "10"),
        max_orders_per_minute=int(orders_per_minute),
        max_open_notional=_above_zero(env, "MT5_BRIDGE_MAX_OPEN_NOTIONAL", "1000000"),
        max_daily_loss=_above_zero(env, "MT5_BRIDGE_MAX_DAILY_LOSS", "50000"),
        max_margin_ratio=_margin_ratio(env),
    )


def _margin_ratio(env: Mapping[str, str]) -> Decimal | None:
    """``MT5_BRIDGE_MAX_MARGIN_RATIO``: the most of the equity the margin in
    use may reach with a new order, above zero and at most 1; unset is no
    cap (refused in ``live``)."""
    name = "MT5_BRIDGE_MAX_MARGIN_RATIO"
    if not env.get(name, "").strip():
        return None
    ratio = _above_zero(env, name, "1")
    if ratio > 1:
        raise ValueError(f"{name} must be at most 1, not {ratio}")
    return ratio


def _load_position_limits(env: Mapping[str, str]) -> PositionLimits | None:
    """``MT5_BRIDGE_POSITION_LIMITS``; unset leaves positions unlimited."""
    raw = env.get(POSITION_LIMITS_ENV_VAR, "").strip()
    return parse_position_limits(raw) if raw else None


def load_limits(env: Mapping[str, str], *, environment: str) -> LoadedLimits:
    """The limits, refused at boot when malformed. A ``live`` bridge also
    refuses a limit left to its default, sized for a demo account, and an
    allowlisted symbol whose root has no position limit: every symbol it may
    trade is capped (plan §107, fail closed)."""
    if environment == "live":
        missing = [name for name in LIMIT_ENV_VARS if not env.get(name, "").strip()]
        if missing:
            raise RuntimeError(
                "the live environment needs every limit set explicitly; missing: "
                + ", ".join(missing)
            )
    loaded = LoadedLimits(
        config=_load_limits_config(env), position_limits=_load_position_limits(env)
    )
    if environment == "live":
        allowlist = loaded.config.symbol_allowlist or frozenset()
        roots = loaded.position_limits
        uncapped = sorted(s for s in allowlist if roots is None or roots.root_of(s) is None)
        if uncapped:
            raise RuntimeError(
                "the live environment caps every allowlisted symbol; no root of "
                f"{POSITION_LIMITS_ENV_VAR} covers {', '.join(uncapped)}"
            )
    return loaded


def refuse_live_hedging(environment: str, accounting: PositionAccounting) -> None:
    """A ``live`` bridge runs only on a NETTING account. The per-side
    position cap and the close rules have been tested only on the fake's
    hedging mode, never on a real hedging account (plan §107, fail closed);
    the boot check of the terminal's mode then keeps the account NETTING."""
    if environment == "live" and accounting is PositionAccounting.HEDGING:
        raise RuntimeError(
            "the live environment runs only on a NETTING account; "
            "MT5_BRIDGE_POSITION_ACCOUNTING is HEDGING"
        )


@dataclass(frozen=True, slots=True)
class CatalogueSource:
    """The account catalogue and the literal secrets reaching it needs."""

    catalogue: AccountCatalogue
    secrets: frozenset[str]


def account_catalogue_from_env(env: Mapping[str, str]) -> CatalogueSource | None:
    """``MT5_BRIDGE_SECRET_BACKEND``: ``env`` (the default) reads one terminal
    account from environment variables and cannot switch; ``openbao`` reads
    the accounts from OpenBao (``mt5_bridge.openbao``, ``MT5_BRIDGE_OPENBAO_*``)."""
    backend = env.get("MT5_BRIDGE_SECRET_BACKEND", "env").strip() or "env"
    if backend == "env":
        return None
    if backend != "openbao":
        raise ValueError(f"unknown MT5_BRIDGE_SECRET_BACKEND={backend!r}")
    settings = OpenBaoSettings.from_env(env)
    if settings is None:
        raise RuntimeError("MT5_BRIDGE_SECRET_BACKEND=openbao requires MT5_BRIDGE_OPENBAO_ADDR")
    catalogue = StoreAccountCatalogue(
        OpenBaoSecretReader(OpenBaoClient(settings)),
        terminal_path=env.get("MT5_BRIDGE_TERMINAL_PATH"),
    )
    return CatalogueSource(catalogue=catalogue, secrets=settings.secrets())


def _wall_clock(env: Mapping[str, str], client: Mt5Client) -> Mt5Client:
    zone = env.get("MT5_BRIDGE_TERMINAL_TIME_ZONE")
    return ServerWallClockTerminal(client, ServerWallClock(zone)) if zone else client


def _catalogue_terminal_client(
    *,
    env: Mapping[str, str],
    clock: Clock,
    credentials: Mt5Credentials,
    catalogue: AccountCatalogue,
    position_accounting: PositionAccounting,
) -> Mt5Client:
    """Log the terminal in to the catalogue account ``credentials``. The
    ``fake`` backend registers every catalogue account as a demo account, so
    switching can be tried without a terminal."""
    backend = env.get("MT5_BRIDGE_CLIENT_BACKEND", "fake")
    if backend == "real":
        if sys.platform != "win32":
            raise RuntimeError(
                "MT5_BRIDGE_CLIENT_BACKEND=real requires Windows (sys.platform == 'win32')"
            )
        from mt5_bridge.mt5.real_client import RealMt5Client  # noqa: PLC0415 - Windows-only import

        client: Mt5Client = RealMt5Client()
        client.connect(credentials)
        return _wall_clock(env, client)
    if backend != "fake":
        raise ValueError(f"unknown MT5_BRIDGE_CLIENT_BACKEND={backend!r}")
    logger.warning(
        "MT5_BRIDGE_CLIENT_BACKEND=fake: local development/demo data only, never production"
    )

    def demo(login: int, server: str) -> AccountInfo:
        return dataclasses.replace(
            _demo_account(), login=login, server=server, position_accounting=position_accounting
        )

    fake = FakeMt5Client(
        symbols=_demo_symbols(), account=demo(credentials.login, credentials.server), clock=clock
    )
    for alias in catalogue.aliases():
        known = catalogue.credentials(alias)
        if known is not None:
            fake.add_account(demo(known.login, known.server), password=known.password)
    fake.connect(credentials)
    return fake


def boot(
    env: Mapping[str, str],
    secrets: SecretReader | None = None,
    observability: Observability | None = None,
    catalogue: AccountCatalogue | None = None,
) -> BootResult:
    """Build every dependency, run boot checks, and return a ready ``AppState``.

    Split from ``main()`` so tests exercise the exact composition path
    without needing a real terminal or an actual HTTP server (tests inject an
    ``InMemorySecretReader``; production reads the secret variables).
    ``main()`` passes the ``Observability`` it already installed process-wide;
    without one, boot builds its own, registered nowhere.

    With an account catalogue (``catalogue``, or ``MT5_BRIDGE_SECRET_BACKEND=
    openbao``) the terminal logs in to the catalogue account the database
    last bound (``core.account_switch``), or to ``MT5_BRIDGE_ACCOUNT`` on
    the first boot, and the account can be switched through the API.
    """
    settings = BridgeSettings.from_env(env)
    # Before anything starts: a malformed limit stops the boot, never a later order.
    limits = load_limits(env, environment=settings.environment)
    refuse_live_hedging(settings.environment, settings.expected_position_accounting)
    position_limits = limits.position_limits
    trading_day_policy = TradingDayPolicy(settings.trading_day_time_zone)
    reader = secrets if secrets is not None else EnvironmentSecretReader(env)
    clock: Clock = SystemClock()
    secret_registry = SecretRegistry()
    if catalogue is None:
        source = account_catalogue_from_env(env)
        if source is not None:
            catalogue = source.catalogue
            secret_registry.add(source.secrets)

    db = BridgeDatabase(settings.db_path)
    active_store = ActiveAccountStore(db)
    if catalogue is not None:
        record = active_store.get()
        alias = record.alias if record is not None else env.get("MT5_BRIDGE_ACCOUNT", "").strip()
        if not alias:
            raise RuntimeError("an account catalogue requires MT5_BRIDGE_ACCOUNT on first boot")
        bound = catalogue.credentials(alias)
        if bound is None:
            raise RuntimeError(f"the account catalogue has no account {alias!r}")
        if (
            record is not None
            and (bound.login, bound.server) != (record.login, record.server)
            and env.get("MT5_BRIDGE_ACCOUNT_REBIND", "").strip() != alias
        ):
            # The secret now names another account than the one the journal,
            # the positions and the daily-loss baseline belong to: never
            # follow it silently (plan §114 binding, audit F1).
            raise RuntimeError(
                f"the catalogue account {alias!r} now names login {bound.login} on "
                f"{bound.server!r}, but the bridge was bound to login {record.login} on "
                f"{record.server!r}; restore the secret, or set "
                f"MT5_BRIDGE_ACCOUNT_REBIND={alias} once the old account holds nothing"
            )
        if record is not None and record.alias != env.get("MT5_BRIDGE_ACCOUNT", record.alias):
            logger.warning(
                "booting on account %r, the one last activated; MT5_BRIDGE_ACCOUNT names "
                "only the first account",
                alias,
            )
        secret_registry.add((bound.password,))
        client = _catalogue_terminal_client(
            env=env,
            clock=clock,
            credentials=bound,
            catalogue=catalogue,
            position_accounting=settings.expected_position_accounting,
        )
        expected_login: int | None = bound.login
        expected_server: str | None = bound.server
    else:
        alias = None
        bound = None
        client = build_mt5_client(env=env, clock=clock, secrets=reader)
        expected_login, expected_server = settings.expected_login, settings.expected_server

    verify_netting_mode(client, expected=settings.expected_position_accounting)
    verify_account_binding(
        client,
        environment=settings.environment,
        expected_login=expected_login,
        expected_server=expected_server,
    )
    account = client.account_info()
    if catalogue is not None and alias is not None and bound is not None:
        active_store.set(
            alias=alias, login=account.login, server=account.server, now=clock.now_utc()
        )
        active_account = ActiveAccount(
            login=account.login, server=account.server, alias=alias, credentials=bound
        )
    else:
        connection = (
            resolve_terminal_connection(env, reader)
            if env.get("MT5_BRIDGE_CLIENT_BACKEND", "fake") == "real"
            else None
        )
        active_account = ActiveAccount(
            login=account.login,
            server=account.server,
            credentials=connection if isinstance(connection, Mt5Credentials) else None,
        )

    # Telemetry (plan §84, ADR-095): available before anything that records
    # a metric (KillSwitch, OrderService) is constructed. The metrics
    # registry backs GET /v1/metrics (api.routes_metrics) -- no separate
    # listener.
    observability = observability or configure_observability(env)
    metrics = observability.metrics

    journal = OrderJournal(db)
    sequence_log = SequenceLog(db)
    kill_switch = KillSwitch(db, now=clock.now_utc(), metrics=metrics)
    dead_man_switch = DeadManSwitch(
        timeout_seconds=settings.dead_man_timeout_seconds, store=DeadManLeaseStore(db)
    )
    if dead_man_switch.expires_at_ms is not None:
        # A lease from before the restart: its client must keep heartbeating,
        # or the first sweep after its deadline cancels the open orders.
        logger.warning(
            "dead-man lease kept across the restart; it expires at %s",
            datetime.fromtimestamp(dead_man_switch.expires_at_ms / 1000, UTC).isoformat(),
        )
    worker = BridgeWorker(client, max_market_poll_backlog=settings.market_poll_backlog_limit)
    worker.start()

    report = reconcile_on_boot(
        journal=journal,
        sequence_log=sequence_log,
        db=db,
        client=client,
        clock=clock,
        window=timedelta(hours=settings.reconciliation_window_hours),
    )
    if report.resolved or report.unknown:
        logger.info("boot reconciliation: resolved=%s unknown=%s", report.resolved, report.unknown)

    clock_drift_state = ClockDriftState()
    equity_tracker = AccountEquityTracker()
    boot_time = clock.now_utc()
    baseline = DailyLossBaseline(db).resolve(
        account_id=str(account.login),
        trading_day_policy=trading_day_policy,
        now=boot_time,
        current_equity=account.equity,
        new_account_allowed=catalogue is not None,
    )
    if baseline.stale:
        # Never silently reset: a foreign baseline is neither trusted nor
        # overwritten (audit F1, plan rule 43). LimitsGuard fails closed on
        # every submission until an operator resolves the mismatch.
        logger.error("daily-loss baseline unavailable: %s", baseline.reason)
        equity_tracker.mark_unavailable(baseline.reason or "daily-loss baseline unavailable")
    else:
        equity_tracker.record(baseline.baseline_equity, now=boot_time)
    equity_tracker.record(account.equity, now=boot_time)  # current reading either way
    equity_tracker.trading_day = trading_day_policy.trading_day(boot_time)
    limits_config = limits.config

    terminal_watchdog_state = TerminalWatchdogState(connected=True)
    terminal_reconnect = (
        terminal_reconnect_for(env, reader)
        if catalogue is None
        else _catalogue_reconnect(active_account)
    )
    order_service = OrderService(
        db=db,
        journal=journal,
        replace_operations=ReplaceOperationStore(db),
        sequence_log=sequence_log,
        limits_guard=LimitsGuard(limits_config),
        kill_switch=kill_switch,
        worker=worker,
        clock=clock,
        magic=settings.magic,
        limits_state_provider=lambda client_order_id: compute_limits_state(
            journal=journal,
            equity_tracker=equity_tracker,
            clock=clock,
            equity_max_age_seconds=settings.equity_max_age_seconds,
            excluding=client_order_id,
            account=active_account.account_id,
        ),
        clock_drift_state=clock_drift_state,
        clock_drift_threshold_seconds=settings.clock_drift_threshold_seconds,
        metrics=metrics,
        reconciliation_window=timedelta(hours=settings.reconciliation_window_hours),
        quote_max_age_seconds=settings.quote_max_age_seconds,
        terminal_watchdog_state=terminal_watchdog_state,
        position_limits=position_limits,
        position_accounting=settings.expected_position_accounting,
        trading_day_policy=trading_day_policy,
        required_lease=dead_man_switch if settings.require_lease else None,
        active_account=active_account,
    )
    secret_registry.add(
        collect_bridge_secrets(terminal_password=_resolve_terminal_password(env, reader))
    )
    log_secrets = secret_registry.values()
    execution_poller = ExecutionPoller(
        db=db,
        journal=journal,
        sequence_log=sequence_log,
        overlap_seconds=settings.execution_poll_overlap_seconds,
    )

    health = HealthState()
    register_state_gauges(
        observability.meter,
        kill_switch=kill_switch,
        dead_man_switch=dead_man_switch,
        terminal_watchdog_state=terminal_watchdog_state,
        clock_drift_state=clock_drift_state,
        health=health,
        clock=clock,
    )

    state = AppState(
        settings=settings,
        worker=worker,
        order_service=order_service,
        journal=journal,
        sequence_log=sequence_log,
        kill_switch=kill_switch,
        dead_man_switch=dead_man_switch,
        audit=AuditLog(db),
        clock=clock,
        execution_poller=execution_poller,
        clock_drift_state=clock_drift_state,
        equity_tracker=equity_tracker,
        active_account=active_account,
        trading_day_policy=trading_day_policy,
        terminal_watchdog_state=terminal_watchdog_state,
        auction_participation_supported=settings.auction_participation_supported,
        auction_window=timedelta(seconds=settings.auction_window_seconds),
        terminal_reconnect=terminal_reconnect,
        book_subscriptions=BookSubscriptions(idle_seconds=settings.book_idle_seconds),
        daily_loss_latch=DailyLossLatch(
            baselines=DailyLossBaseline(db),
            trading_day_policy=trading_day_policy,
            kill_switch=kill_switch,
            max_daily_loss=limits_config.max_daily_loss,
            new_account_allowed=catalogue is not None,
        ),
        health=health,
        metrics_registry=observability.registry,
        metrics=metrics,
        meter=observability.meter,
        account_switcher=None
        if catalogue is None
        else AccountSwitcher(
            catalogue=catalogue,
            active=active_account,
            store=active_store,
            db=db,
            worker=worker,
            journal=journal,
            order_service=order_service,
            kill_switch=kill_switch,
            equity_tracker=equity_tracker,
            trading_day_policy=trading_day_policy,
            clock=clock,
            environment=settings.environment,
            position_accounting=settings.expected_position_accounting,
            secrets=secret_registry,
            terminal_watchdog_state=terminal_watchdog_state,
        ),
        secret_registry=secret_registry,
    )
    return BootResult(
        state=state,
        reconciled_resolved=report.resolved,
        reconciled_unknown=report.unknown,
        log_secrets=log_secrets,
    )


def main() -> None:  # pragma: no cover - exercised via boot()/create_app() in tests
    import uvicorn

    from mt5_bridge.core.log_redaction import install as install_log_redaction

    logging.basicConfig(level=logging.INFO)
    # One JSON object per record (plan §3.13, §84); the redacting filter
    # installed below still runs first, since it attaches to these same
    # handlers rather than replacing them.
    formatter = JsonLogFormatter(deployment_environment=os.environ.get("MT5_BRIDGE_ENVIRONMENT"))
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
    # Traces, metrics and logs (docs/observability.md): one bootstrap, whose
    # shutdown flushes all three at exit. Its log handler joins root here, so
    # the redaction installed below covers it like the stdout handler.
    observability = configure_observability(os.environ)
    observability.install()
    options = serve_options(os.environ)
    result = boot(os.environ, observability=observability)
    redactor = install_log_redaction(secrets=result.log_secrets)
    observability.redact(result.log_secrets)

    # A password first read after boot (an account switched to later) is
    # hidden from the logs as soon as it is read.
    def hide(values: frozenset[str]) -> None:
        redactor.add_secrets(values)
        observability.redact(values)

    result.state.secret_registry.attach(hide)
    app = create_app(
        result.state,
        start_background_loops_on_startup=True,
        grpc_options=grpc_serve_options(os.environ, options),
    )
    logger.info("mt5-bridge starting", extra=ocsf.lifecycle_log_extra(ocsf.LifecycleActivity.START))
    uvicorn.run(
        app,
        host=options.host,
        port=options.port,
        ssl_certfile=options.certfile,
        ssl_keyfile=options.keyfile,
        # uvicorn's own logging config would attach its own, unfiltered
        # handlers and stop its records propagating to root — disabled so
        # every uvicorn record reaches the redacting handler installed above.
        log_config=None,
    )
    logger.info("mt5-bridge stopped", extra=ocsf.lifecycle_log_extra(ocsf.LifecycleActivity.STOP))


if __name__ == "__main__":  # pragma: no cover
    main()
