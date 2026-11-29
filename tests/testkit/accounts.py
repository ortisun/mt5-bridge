"""An app whose terminal can switch between catalogue accounts."""

import dataclasses
from collections.abc import Mapping

from fastapi import FastAPI

from mt5_bridge.accounts import ActiveAccount, InMemoryAccountCatalogue, SecretRegistry
from mt5_bridge.api.app import create_app
from mt5_bridge.api.app_state import AppState
from mt5_bridge.core.account_switch import AccountSwitcher, ActiveAccountStore
from mt5_bridge.mt5.fake_client import FakeMt5Client
from mt5_bridge.mt5.models import AccountInfo, Mt5Credentials

from testkit.app_builder import build_test_app_state
from testkit.fixtures import default_account

FIRST = "first"
FIRST_PASSWORD = "first-pw"


def credentials_of(account: AccountInfo, password: str) -> Mt5Credentials:
    return Mt5Credentials(login=account.login, password=password, server=account.server)


def build_switching_app(
    others: Mapping[str, tuple[AccountInfo, str]],
    *,
    catalogue_overrides: Mapping[str, Mt5Credentials] | None = None,
) -> tuple[FastAPI, FakeMt5Client, AppState, InMemoryAccountCatalogue]:
    """The test app bound to catalogue account ``first`` (the default
    account); ``others`` are the other accounts, each with its password.
    ``catalogue_overrides`` puts in the catalogue what the terminal will not
    accept, for a refused switch."""
    base, fake = build_test_app_state()
    first = default_account()
    fake.add_account(first, password=FIRST_PASSWORD)
    accounts = {FIRST: credentials_of(first, FIRST_PASSWORD)}
    for alias, (account, password) in others.items():
        fake.add_account(account, password=password)
        accounts[alias] = credentials_of(account, password)
    accounts.update(catalogue_overrides or {})
    catalogue = InMemoryAccountCatalogue(accounts)
    active = ActiveAccount(
        login=first.login, server=first.server, alias=FIRST, credentials=accounts[FIRST]
    )
    db = base.journal.db
    secrets = SecretRegistry((FIRST_PASSWORD,))
    switcher = AccountSwitcher(
        catalogue=catalogue,
        active=active,
        store=ActiveAccountStore(db),
        db=db,
        worker=base.worker,
        journal=base.journal,
        order_service=base.order_service,
        kill_switch=base.kill_switch,
        equity_tracker=base.equity_tracker,
        trading_day_policy=base.trading_day_policy,
        clock=base.clock,
        environment=base.settings.environment,
        position_accounting=base.settings.expected_position_accounting,
        secrets=secrets,
        terminal_watchdog_state=base.terminal_watchdog_state,
    )
    state = dataclasses.replace(
        base, active_account=active, account_switcher=switcher, secret_registry=secrets
    )
    return create_app(state), fake, state, catalogue
