"""The MT5 accounts the bridge may log the terminal in to, and the active one.

An account catalogue is a secret store the operator fills: one secret per
account at ``accounts/<alias>``, with the fields ``login``, ``password`` and
``server`` (OpenBao, ``mt5_bridge.openbao``). The bridge reads it; it never
writes it, and the API never returns a password. Only how to reach the store
comes from the environment (ADR-079): the credentials stay in it.

``ActiveAccount`` is the one place that says which account the process is
bound to now. Boot binds it (plan §114), ``core.account_switch`` changes it,
and everything that names the account (the audit trail, the stream actor, the
watchdog's reconnect) reads it here instead of keeping its own copy.

``SecretRegistry`` collects every literal secret the process learns, so the
log redaction (``core.log_redaction``) also hides a password first read after
boot, when the terminal switches to an account added to the store later.
"""

import re
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol

from mt5_bridge.mt5.models import Mt5Credentials

ACCOUNTS_PATH = "accounts"
_ALIAS = re.compile(r"[A-Za-z0-9._-]{1,64}")


class AccountCatalogueError(Exception):
    """The secret store could not be read; nothing about the accounts is known."""


class InvalidAccountSecret(Exception):
    """An account secret lacks a field or has a login that is not a number.

    The message names the alias and the field, never a value."""


def is_valid_alias(alias: str) -> bool:
    return _ALIAS.fullmatch(alias) is not None and alias not in {".", ".."}


@dataclass(frozen=True, slots=True)
class AccountEntry:
    """What the API may say about an account: never its password."""

    alias: str
    login: int
    server: str


class AccountCatalogue(Protocol):
    def aliases(self) -> tuple[str, ...]: ...

    def credentials(self, alias: str) -> Mt5Credentials | None:
        """``None`` when the store has no account under ``alias``."""
        ...


class SecretStore(Protocol):
    def read(self, path: str) -> Mapping[str, str] | None: ...

    def list(self, path: str) -> tuple[str, ...]: ...


def _credentials(
    alias: str, secret: Mapping[str, str], terminal_path: str | None
) -> Mt5Credentials:
    missing = [name for name in ("login", "password", "server") if not secret.get(name)]
    if missing:
        raise InvalidAccountSecret(f"account {alias!r} lacks {', '.join(missing)}")
    login = secret["login"].strip()
    if not login.isdigit():
        raise InvalidAccountSecret(f"account {alias!r} has a login that is not a number")
    return Mt5Credentials(
        login=int(login),
        password=secret["password"],
        server=secret["server"].strip(),
        path=terminal_path,
    )


class StoreAccountCatalogue:
    """The catalogue over a secret store (``OpenBaoSecretReader``). Each call
    reads the store again: an account the operator adds or rotates is seen
    without a restart."""

    def __init__(self, store: SecretStore, *, terminal_path: str | None = None) -> None:
        self._store = store
        self._terminal_path = terminal_path

    def aliases(self) -> tuple[str, ...]:
        try:
            names = self._store.list(ACCOUNTS_PATH)
        except Exception as error:
            raise AccountCatalogueError(
                f"the account store could not be listed ({type(error).__name__})"
            ) from None
        return tuple(name for name in names if is_valid_alias(name))

    def credentials(self, alias: str) -> Mt5Credentials | None:
        if not is_valid_alias(alias):
            return None
        try:
            secret = self._store.read(f"{ACCOUNTS_PATH}/{alias}")
        except Exception as error:
            raise AccountCatalogueError(
                f"the account store could not be read ({type(error).__name__})"
            ) from None
        return None if secret is None else _credentials(alias, secret, self._terminal_path)


class InMemoryAccountCatalogue:
    """Test/development fake; never a production catalogue."""

    def __init__(self, accounts: dict[str, Mt5Credentials] | None = None) -> None:
        self.accounts = dict(accounts or {})

    def aliases(self) -> tuple[str, ...]:
        return tuple(sorted(self.accounts))

    def credentials(self, alias: str) -> Mt5Credentials | None:
        return self.accounts.get(alias)


def entry_of(alias: str, credentials: Mt5Credentials) -> AccountEntry:
    return AccountEntry(alias=alias, login=credentials.login, server=credentials.server)


class ActiveAccount:
    """The account the process is bound to. ``alias`` and ``credentials`` are
    ``None`` when the terminal was attached already logged in, or logged in
    from environment variables: then the account cannot be switched."""

    def __init__(
        self,
        *,
        login: int,
        server: str,
        alias: str | None = None,
        credentials: Mt5Credentials | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._login = login
        self._server = server
        self._alias = alias
        self._credentials = credentials

    @property
    def account_id(self) -> str:
        """The account as the audit trail and the OCSF actor name it."""
        with self._lock:
            return str(self._login)

    @property
    def login(self) -> int:
        with self._lock:
            return self._login

    @property
    def server(self) -> str:
        with self._lock:
            return self._server

    @property
    def alias(self) -> str | None:
        with self._lock:
            return self._alias

    @property
    def credentials(self) -> Mt5Credentials | None:
        with self._lock:
            return self._credentials

    def bind(self, *, alias: str, credentials: Mt5Credentials) -> None:
        with self._lock:
            self._alias = alias
            self._credentials = credentials
            self._login = credentials.login
            self._server = credentials.server


class SecretRegistry:
    """Every literal secret value the process holds, for log redaction.

    ``attach`` is how ``main`` connects the redaction once it is installed:
    the values already registered are passed at once, the later ones as they
    arrive."""

    def __init__(self, values: Iterable[str] = ()) -> None:
        self._lock = threading.Lock()
        self._values: set[str] = {value for value in values if value}
        self._sinks: list[Callable[[frozenset[str]], None]] = []

    def add(self, values: Iterable[str]) -> None:
        with self._lock:
            new = frozenset(value for value in values if value and value not in self._values)
            self._values.update(new)
            sinks = tuple(self._sinks)
        if new:
            for sink in sinks:
                sink(new)

    def attach(self, sink: Callable[[frozenset[str]], None]) -> None:
        with self._lock:
            self._sinks.append(sink)
            current = frozenset(self._values)
        if current:
            sink(current)

    def values(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._values)


__all__ = [
    "ACCOUNTS_PATH",
    "AccountCatalogue",
    "AccountCatalogueError",
    "AccountEntry",
    "ActiveAccount",
    "InMemoryAccountCatalogue",
    "InvalidAccountSecret",
    "SecretRegistry",
    "SecretStore",
    "StoreAccountCatalogue",
    "entry_of",
    "is_valid_alias",
]
