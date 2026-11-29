"""The account catalogue over a secret store, and the secret registry."""

from collections.abc import Mapping

import pytest

from mt5_bridge.accounts import (
    AccountCatalogueError,
    InvalidAccountSecret,
    SecretRegistry,
    StoreAccountCatalogue,
    is_valid_alias,
)
from mt5_bridge.openbao import OpenBaoError


class Store:
    def __init__(self, secrets: Mapping[str, Mapping[str, str]], *, fail: bool = False) -> None:
        self.secrets = secrets
        self.fail = fail

    def read(self, path: str) -> Mapping[str, str] | None:
        if self.fail:
            raise OpenBaoError("OpenBao read failed: HTTP 500")
        return self.secrets.get(path)

    def list(self, path: str) -> tuple[str, ...]:
        if self.fail:
            raise OpenBaoError("OpenBao list failed: HTTP 500")
        return tuple(sorted(key.removeprefix(f"{path}/") for key in self.secrets))


def test_an_account_secret_becomes_credentials_with_the_terminal_path() -> None:
    catalogue = StoreAccountCatalogue(
        Store({"accounts/main": {"login": " 123 ", "password": "pw", "server": "Broker-DEMO"}}),
        terminal_path="C:/MT5/terminal64.exe",
    )

    credentials = catalogue.credentials("main")

    assert catalogue.aliases() == ("main",)
    assert credentials is not None
    assert (credentials.login, credentials.server, credentials.path) == (
        123,
        "Broker-DEMO",
        "C:/MT5/terminal64.exe",
    )
    assert "pw" not in repr(credentials)


def test_an_absent_account_is_none_and_an_invalid_alias_is_never_read() -> None:
    store = Store({})
    catalogue = StoreAccountCatalogue(store)

    assert catalogue.credentials("main") is None
    assert catalogue.credentials("../sys") is None


@pytest.mark.parametrize(
    ("secret", "fault"),
    [
        ({"login": "1", "server": "s"}, "password"),
        ({"login": "x", "password": "p", "server": "s"}, "number"),
    ],
    ids=["missing-password", "login-not-a-number"],
)
def test_an_incomplete_secret_names_the_field_never_the_value(
    secret: Mapping[str, str], fault: str
) -> None:
    catalogue = StoreAccountCatalogue(Store({"accounts/main": secret}))

    with pytest.raises(InvalidAccountSecret, match=fault) as raised:
        catalogue.credentials("main")

    assert "main" in str(raised.value)
    assert "p" != str(raised.value)


def test_a_store_failure_says_only_what_kind_it_was() -> None:
    catalogue = StoreAccountCatalogue(Store({}, fail=True))

    with pytest.raises(AccountCatalogueError, match="OpenBaoError"):
        catalogue.aliases()
    with pytest.raises(AccountCatalogueError):
        catalogue.credentials("main")


def test_aliases_the_store_lists_but_the_bridge_cannot_address_are_left_out() -> None:
    catalogue = StoreAccountCatalogue(
        Store({"accounts/ok": {}, "accounts/with space": {}, "accounts/also.ok-1": {}})
    )

    assert catalogue.aliases() == ("also.ok-1", "ok")
    assert is_valid_alias("a" * 64) and not is_valid_alias("a" * 65)


def test_the_registry_hands_earlier_and_later_secrets_to_a_sink() -> None:
    registry = SecretRegistry(("boot-pw", ""))
    seen: list[frozenset[str]] = []

    registry.attach(seen.append)
    registry.add(("later-pw", "boot-pw"))
    registry.add(("later-pw",))

    assert seen == [frozenset({"boot-pw"}), frozenset({"later-pw"})]
    assert registry.values() == {"boot-pw", "later-pw"}
