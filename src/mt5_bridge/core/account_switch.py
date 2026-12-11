"""Switching the terminal to another account of the operator's catalogue.

Plan §114 binds the process to one account at boot; this module lets that
binding move, on request, to another account the operator registered in the
secret store (``mt5_bridge.accounts``). Every rule that made the boot binding
safe applies to the new account too: it must be an account of the
deployment's environment (demo, paper or live, ``supervisor``), keep the
position accounting the deployment declares, and be the login and server
its secret names.

A switch happens only when nothing would be left behind on the old account
unmanaged: no order the journal still follows (open, RECEIVED or UNKNOWN,
plan rule 43), no open order and no open position at the terminal. While it
runs, ``OrderService`` refuses every new order. If the terminal refuses the
new account, or the new account fails a check, the terminal is logged back
in to the old one and checked again; if that fails, the kill switch is set to
HALT_NEW_ORDERS, the terminal session is shut down and marked disconnected,
and the watchdog's reconnect (which follows ``ActiveAccount``, still the old
account) logs in to the old account. The same happens when recording the
new binding fails after the terminal already moved. A switch never starts
while the kill switch is engaged.

After a switch the new account has its own daily-loss baseline (audit F1,
one row per account), the active account is persisted, so a restart logs in
to it again, and its password joins the log redaction.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Never

from mt5_bridge.accounts import (
    AccountCatalogue,
    AccountEntry,
    ActiveAccount,
    SecretRegistry,
    entry_of,
)
from mt5_bridge.clock import Clock
from mt5_bridge.core.daily_loss_baseline import DailyLossBaseline, TradingDayPolicy
from mt5_bridge.core.database import BridgeDatabase
from mt5_bridge.core.kill_switch import KillSwitch, KillSwitchAction
from mt5_bridge.core.limits_state_provider import AccountEquityTracker
from mt5_bridge.core.order_journal import OrderJournal
from mt5_bridge.core.order_service import OrderService, WorkerUnavailable
from mt5_bridge.core.supervisor import (
    AccountBindingMismatch,
    NettingModeMismatch,
    verify_account_binding,
    verify_netting_mode,
)
from mt5_bridge.core.terminal_watchdog import TerminalWatchdogState
from mt5_bridge.core.worker import (
    BridgeWorker,
    CommandPriority,
    WorkerQueueSaturated,
    WorkerStopped,
)
from mt5_bridge.mt5.client import Mt5Client
from mt5_bridge.mt5.errors import Mt5ConnectionLost
from mt5_bridge.mt5.models import AccountInfo, Mt5Credentials, PositionAccounting


class AccountsUnavailable(Exception):
    """No account catalogue is configured, or the process was not bound
    through it (an attached terminal, environment credentials): there is no
    account to switch to, nor credentials to return to."""


class AccountNotFound(Exception):
    def __init__(self, alias: str) -> None:
        super().__init__(f"the account catalogue has no account {alias!r}")
        self.alias = alias


class AccountSwitchBlocked(Exception):
    """The current account still has something the bridge must not leave."""


class AccountSwitchRefused(Exception):
    """The new account was refused or failed a check; the message says
    which account the terminal is on now."""


@dataclass(frozen=True, slots=True)
class ActiveAccountRecord:
    alias: str
    login: int
    server: str


class ActiveAccountStore:
    """The persisted binding: which catalogue account boot logs in to."""

    def __init__(self, db: BridgeDatabase) -> None:
        self._db = db

    def get(self) -> ActiveAccountRecord | None:
        row = self._db.fetchone("SELECT alias, login, server FROM active_account WHERE id = 1")
        if row is None:
            return None
        return ActiveAccountRecord(
            alias=str(row["alias"]), login=int(row["login"]), server=str(row["server"])
        )

    def set(self, *, alias: str, login: int, server: str, now: datetime) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO active_account (id, alias, login, server, updated_at) "
                "VALUES (1, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET alias = excluded.alias, "
                "login = excluded.login, server = excluded.server, "
                "updated_at = excluded.updated_at",
                (alias, login, server, now.isoformat()),
            )


@dataclass(frozen=True, slots=True)
class CatalogueAccount:
    entry: AccountEntry
    active: bool


@dataclass(frozen=True, slots=True)
class SwitchResult:
    entry: AccountEntry
    switched: bool
    """False when the account was already the active one: nothing was done."""


class AccountSwitcher:
    def __init__(
        self,
        *,
        catalogue: AccountCatalogue,
        active: ActiveAccount,
        store: ActiveAccountStore,
        db: BridgeDatabase,
        worker: BridgeWorker,
        journal: OrderJournal,
        order_service: OrderService,
        kill_switch: KillSwitch,
        equity_tracker: AccountEquityTracker,
        trading_day_policy: TradingDayPolicy,
        clock: Clock,
        environment: str,
        position_accounting: PositionAccounting,
        secrets: SecretRegistry,
        terminal_watchdog_state: TerminalWatchdogState,
    ) -> None:
        self._catalogue = catalogue
        self._watchdog = terminal_watchdog_state
        self._active = active
        self._store = store
        self._db = db
        self._worker = worker
        self._journal = journal
        self._order_service = order_service
        self._kill_switch = kill_switch
        self._equity_tracker = equity_tracker
        self._trading_day_policy = trading_day_policy
        self._clock = clock
        self._environment = environment
        self._position_accounting = position_accounting
        self._secrets = secrets
        self._lock = asyncio.Lock()

    async def list_accounts(self) -> tuple[CatalogueAccount, ...]:
        """Every account of the catalogue, the active one marked. An alias
        whose secret vanished between the list and the read is left out."""
        aliases = await asyncio.to_thread(self._catalogue.aliases)
        accounts: list[CatalogueAccount] = []
        for alias in aliases:
            credentials = await asyncio.to_thread(self._catalogue.credentials, alias)
            if credentials is None:
                continue
            accounts.append(
                CatalogueAccount(
                    entry=entry_of(alias, credentials), active=alias == self._active.alias
                )
            )
        return tuple(accounts)

    async def activate(self, alias: str) -> SwitchResult:
        """Bind the terminal to catalogue account ``alias``. Activating the
        active account does nothing and says so (``switched`` false), so a
        repeated request is safe."""
        async with self._lock:
            previous = self._active.credentials
            previous_alias = self._active.alias
            if previous is None or previous_alias is None:
                raise AccountsUnavailable(
                    "the process was not bound through the account catalogue; "
                    "the account cannot be switched"
                )
            credentials = await asyncio.to_thread(self._catalogue.credentials, alias)
            if credentials is None:
                raise AccountNotFound(alias)
            if alias == previous_alias:
                return SwitchResult(entry=entry_of(alias, credentials), switched=False)
            if self._kill_switch.blocks_new_orders():
                # FLATTEN or CANCEL_ALL may still be working on this account,
                # and a halt after a failed switch waits for an operator.
                raise AccountSwitchBlocked(
                    f"the kill switch is {self._kill_switch.status().state.value}; "
                    "rearm it before switching accounts"
                )

            self._require_nothing_in_the_journal()
            self._order_service.begin_account_switch()
            try:
                # Again, now that no new order can start: one may have been
                # journaled between the first check and the gate.
                self._require_nothing_in_the_journal()
                try:
                    account = await asyncio.wrap_future(
                        self._worker.submit(
                            CommandPriority.ORDER,
                            lambda client: self._switch(client, previous, credentials),
                        )
                    )
                except (WorkerQueueSaturated, WorkerStopped) as error:
                    raise WorkerUnavailable(error) from error
                try:
                    self._bind(alias, credentials, account)
                except Exception as error:
                    # The terminal is on the new account but the bridge could
                    # not record it: go back, so both agree on the old one.
                    reason = f"the binding could not be recorded ({type(error).__name__})"
                    await asyncio.wrap_future(
                        self._worker.submit(
                            CommandPriority.ORDER,
                            lambda client: self._return_to(client, previous, reason=reason),
                        )
                    )
            finally:
                self._order_service.end_account_switch()
            return SwitchResult(entry=entry_of(alias, credentials), switched=True)

    def _require_nothing_in_the_journal(self) -> None:
        pending = self._journal.list_open_exposure_no_transaction()
        if pending:
            ids = ", ".join(sorted(entry.client_order_id for entry in pending)[:5])
            raise AccountSwitchBlocked(
                f"{len(pending)} order(s) still open or unconfirmed in the journal ({ids}); "
                "cancel or reconcile them first"
            )

    def _switch(
        self, client: Mt5Client, previous: Mt5Credentials, credentials: Mt5Credentials
    ) -> AccountInfo:
        """Runs on the worker thread, so no other terminal command interleaves."""
        if client.orders(strict=True) or client.positions(strict=True):
            raise AccountSwitchBlocked(
                "the current account has open orders or positions at the terminal; "
                "close them first (FLATTEN closes every position)"
            )
        try:
            client.login(credentials)
            verify_netting_mode(client, expected=self._position_accounting)
            verify_account_binding(
                client,
                environment=self._environment,
                expected_login=credentials.login,
                expected_server=credentials.server,
            )
            return client.account_info()
        except (Mt5ConnectionLost, NettingModeMismatch, AccountBindingMismatch) as error:
            reason = "login refused" if isinstance(error, Mt5ConnectionLost) else str(error)
            self._return_to(client, previous, reason=reason)

    def _return_to(self, client: Mt5Client, previous: Mt5Credentials, *, reason: str) -> Never:
        try:
            client.login(previous)
            back = client.account_info()
            if (back.login, back.server) != (previous.login, previous.server):
                raise Mt5ConnectionLost("the terminal is not on the previous account")
        except Mt5ConnectionLost:
            # The terminal may still be on the refused account and connected:
            # halt, shut the session down and let the watchdog log in to the
            # active (previous) account, so nothing reaches the wrong one.
            self._kill_switch.activate(
                KillSwitchAction.HALT_NEW_ORDERS,
                reason="account switch failed and the terminal could not log back in",
                now=self._clock.now_utc(),
            )
            self._watchdog.connected = False
            try:
                client.disconnect()
            except Mt5ConnectionLost:
                pass
            raise AccountSwitchRefused(
                f"the new account was refused ({reason}) and the terminal could not log back "
                f"in to account {previous.login}; the kill switch is HALTED and the watchdog "
                "reconnects to that account"
            ) from None
        raise AccountSwitchRefused(
            f"the new account was refused ({reason}); the terminal is back on account "
            f"{previous.login}"
        )

    def _bind(self, alias: str, credentials: Mt5Credentials, account: AccountInfo) -> None:
        """What can fail (the database) runs first; the in-memory binding
        changes only once both rows are written."""
        now = self._clock.now_utc()
        self._secrets.add((credentials.password,))
        baseline = DailyLossBaseline(self._db).resolve(
            account_id=str(account.login),
            trading_day_policy=self._trading_day_policy,
            now=now,
            current_equity=account.equity,
            new_account_allowed=True,
        )
        self._store.set(alias=alias, login=account.login, server=account.server, now=now)
        self._active.bind(alias=alias, credentials=credentials)
        self._equity_tracker.rebind(
            baseline_equity=None if baseline.stale else baseline.baseline_equity,
            current_equity=account.equity,
            now=now,
            unavailable_reason=baseline.reason if baseline.stale else None,
            trading_day=self._trading_day_policy.trading_day(now),
        )


__all__ = [
    "AccountNotFound",
    "AccountSwitchBlocked",
    "AccountSwitchRefused",
    "AccountSwitcher",
    "AccountsUnavailable",
    "ActiveAccountRecord",
    "ActiveAccountStore",
    "CatalogueAccount",
    "SwitchResult",
]
