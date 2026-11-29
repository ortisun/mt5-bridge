"""Switching the terminal between the accounts of the operator's catalogue."""

import dataclasses
from decimal import Decimal

from fastapi import FastAPI

from mt5_bridge.accounts import InMemoryAccountCatalogue
from mt5_bridge.api.app_state import AppState
from mt5_bridge.core.account_switch import ActiveAccountStore
from mt5_bridge.core.daily_loss_baseline import DailyLossBaseline
from mt5_bridge.mt5.fake_client import FakeMt5Client
from mt5_bridge.mt5.models import AccountTradeMode, Mt5Credentials

from testkit.accounts import FIRST, build_switching_app
from testkit.app_builder import build_test_app
from testkit.contracts import assert_conforms, load_openapi, openapi_schema_validator
from testkit.fixtures import WINZ25, default_account
from testkit.http_client import TypedTestClient

OPENAPI = load_openapi()
SECOND = "second"
SECOND_ACCOUNT = dataclasses.replace(
    default_account(login=87654321), server="Demo-2", equity=Decimal("5000.00")
)


def switching_app(
    *, catalogue_overrides: dict[str, Mt5Credentials] | None = None
) -> tuple[FastAPI, FakeMt5Client, AppState, InMemoryAccountCatalogue]:
    return build_switching_app(
        {SECOND: (SECOND_ACCOUNT, "second-pw")}, catalogue_overrides=catalogue_overrides
    )


def test_the_catalogue_lists_every_account_and_marks_the_active_one() -> None:
    app, _fake, _state, _catalogue = switching_app()
    with TypedTestClient(app) as http:
        response = http.get("/v1/accounts")

    assert response.status_code == 200
    assert response.json() == [
        {"alias": FIRST, "login": 12345678, "server": "Demo", "active": True},
        {"alias": SECOND, "login": 87654321, "server": "Demo-2", "active": False},
    ]
    for entry in response.json():
        assert_conforms(openapi_schema_validator(OPENAPI, "AccountEntry"), entry)
    assert "password" not in response.text


def test_activating_an_account_binds_everything_to_it() -> None:
    app, _fake, state, _catalogue = switching_app()
    with TypedTestClient(app) as http:
        response = http.post(f"/v1/accounts/{SECOND}/activate")
        account = http.get("/v1/account").json()
        listed = http.get("/v1/accounts").json()

    body = response.json()
    assert response.status_code == 200
    assert body == {
        "alias": SECOND,
        "login": 87654321,
        "server": "Demo-2",
        "active": True,
        "switched": True,
    }
    assert_conforms(openapi_schema_validator(OPENAPI, "AccountActivation"), body)
    assert (account["alias"], account["login"], account["server"]) == (SECOND, 87654321, "Demo-2")
    assert_conforms(openapi_schema_validator(OPENAPI, "AccountResponse"), account)
    assert [entry["active"] for entry in listed] == [False, True]
    assert state.expected_account_id == "87654321"
    record = ActiveAccountStore(state.journal.db).get()
    assert record is not None and record.alias == SECOND
    assert "second-pw" in state.secret_registry.values()
    assert state.equity_tracker.session_start_equity == Decimal("5000.00")
    assert state.equity_tracker.evidence_unavailable_reason is None
    audit = state.audit.list_no_transaction()[-1]
    assert (audit.path, audit.outcome) == (f"/v1/accounts/{SECOND}/activate", "SWITCHED")


def test_activating_the_active_account_changes_nothing() -> None:
    app, _fake, _state, _catalogue = switching_app()
    with TypedTestClient(app) as http:
        response = http.post(f"/v1/accounts/{FIRST}/activate")

    assert response.status_code == 200
    assert response.json()["switched"] is False


def test_switching_back_reuses_the_first_accounts_own_baseline() -> None:
    app, _fake, state, _catalogue = switching_app()
    with TypedTestClient(app) as http:
        http.post(f"/v1/accounts/{SECOND}/activate")
        http.post(f"/v1/accounts/{FIRST}/activate")

    stored = DailyLossBaseline(state.journal.db).resolve(
        account_id="87654321",
        trading_day_policy=state.trading_day_policy,
        now=state.clock.now_utc(),
        current_equity=Decimal(1),
    )
    assert stored.baseline_equity == Decimal("5000.00")
    assert state.expected_account_id == "12345678"


def test_an_unknown_alias_is_not_found_and_a_malformed_one_is_invalid() -> None:
    app, _fake, _state, _catalogue = switching_app()
    with TypedTestClient(app) as http:
        unknown = http.post("/v1/accounts/nobody/activate")
        malformed = http.post("/v1/accounts/no%20body/activate")

    assert (unknown.status_code, unknown.json()["code"]) == (404, "AccountNotFound")
    assert malformed.status_code == 422


def test_an_open_position_blocks_the_switch() -> None:
    app, fake, state, _catalogue = switching_app()
    fake.set_tick(WINZ25, bid=Decimal(100), ask=Decimal(101), last=Decimal(100), volume=Decimal(1))
    with TypedTestClient(app) as http:
        http.post(
            "/v1/orders",
            json={
                "client_order_id": "o-1",
                "symbol": WINZ25,
                "side": "BUY",
                "type": "MARKET",
                "volume": "1",
                "time_in_force": "DAY",
            },
        )
        response = http.post(f"/v1/accounts/{SECOND}/activate")

    assert (response.status_code, response.json()["code"]) == (409, "AccountSwitchBlocked")
    assert "positions" in response.json()["detail"]
    assert state.expected_account_id == "12345678"


def test_an_order_the_journal_still_follows_blocks_the_switch() -> None:
    app, _fake, _state, _catalogue = switching_app()
    with TypedTestClient(app) as http:
        http.post(
            "/v1/orders",
            json={
                "client_order_id": "rest-1",
                "symbol": WINZ25,
                "side": "BUY",
                "type": "LIMIT",
                "price": "90",
                "volume": "1",
                "time_in_force": "DAY",
            },
        )
        response = http.post(f"/v1/accounts/{SECOND}/activate")

    assert response.status_code == 409
    assert "rest-1" in response.json()["detail"]


def test_a_refused_login_leaves_the_terminal_on_the_previous_account() -> None:
    wrong = Mt5Credentials(login=87654321, password="not-it", server="Demo-2")
    app, _fake, state, _catalogue = switching_app(catalogue_overrides={SECOND: wrong})
    with TypedTestClient(app) as http:
        response = http.post(f"/v1/accounts/{SECOND}/activate")
        account = http.get("/v1/account").json()

    assert (response.status_code, response.json()["code"]) == (409, "AccountSwitchRefused")
    assert "back on account 12345678" in response.json()["detail"]
    assert account["login"] == 12345678
    assert state.expected_account_id == "12345678"
    assert state.kill_switch.status().state.value == "NORMAL"


def test_an_account_of_another_environment_is_refused_and_rolled_back() -> None:
    real = dataclasses.replace(SECOND_ACCOUNT, trade_mode=AccountTradeMode.REAL)
    app, _fake, state, _catalogue = build_switching_app({SECOND: (real, "second-pw")})
    with TypedTestClient(app) as http:
        response = http.post(f"/v1/accounts/{SECOND}/activate")
        account = http.get("/v1/account").json()

    assert response.status_code == 409
    assert "not allowed" in response.json()["detail"]
    assert account["login"] == 12345678
    assert state.active_account.alias == FIRST


def test_without_a_catalogue_the_accounts_are_unavailable() -> None:
    app, _fake, _state = build_test_app()
    with TypedTestClient(app) as http:
        listed = http.get("/v1/accounts")
        activated = http.post("/v1/accounts/x/activate")
        account = http.get("/v1/account").json()

    assert (listed.status_code, listed.json()["code"]) == (409, "AccountsUnavailable")
    assert activated.status_code == 409
    assert account["alias"] is None


def test_an_order_during_a_switch_is_rejected() -> None:
    app, fake, state, _catalogue = switching_app()
    fake.set_tick(WINZ25, bid=Decimal(100), ask=Decimal(101), last=Decimal(100), volume=Decimal(1))
    state.order_service.begin_account_switch()
    with TypedTestClient(app) as http:
        response = http.post(
            "/v1/orders",
            json={
                "client_order_id": "o-1",
                "symbol": WINZ25,
                "side": "BUY",
                "type": "MARKET",
                "volume": "1",
                "time_in_force": "DAY",
            },
        )

    assert (response.json()["state"], response.json()["reason"]) == (
        "REJECTED",
        "account switch in progress",
    )


def test_the_account_channel_publishes_the_new_account() -> None:
    app, _fake, _state, _catalogue = switching_app()
    with TypedTestClient(app) as http, http.websocket_connect("/v1/stream") as ws:
        ws.send_json({"op": "subscribe", "channel": "account"})
        before = ws.receive_json()
        http.post(f"/v1/accounts/{SECOND}/activate")
        ws.send_json({"op": "ping"})
        messages = [ws.receive_json(), ws.receive_json()]

    after = next(m for m in messages if m["metadata"]["event_code"] == "account")
    assert before["unmapped"]["payload"]["login"] == 12345678
    assert after["unmapped"]["payload"]["login"] == 87654321


class TestReviewedFailureModes:
    def test_a_failed_attempt_is_audited_with_its_problem_code(self) -> None:
        app, fake, state, _catalogue = switching_app()
        fake.set_tick(
            WINZ25, bid=Decimal(100), ask=Decimal(101), last=Decimal(100), volume=Decimal(1)
        )
        with TypedTestClient(app) as http:
            http.post(
                "/v1/orders",
                json={
                    "client_order_id": "o-1",
                    "symbol": WINZ25,
                    "side": "BUY",
                    "type": "MARKET",
                    "volume": "1",
                    "time_in_force": "DAY",
                },
            )
            http.post(f"/v1/accounts/{SECOND}/activate")

        audit = state.audit.list_no_transaction()[-1]
        assert (audit.path, audit.outcome) == (
            f"/v1/accounts/{SECOND}/activate",
            "AccountSwitchBlocked",
        )

    def test_no_switch_while_the_kill_switch_is_engaged(self) -> None:
        app, _fake, state, _catalogue = switching_app()
        with TypedTestClient(app) as http:
            http.post("/v1/kill-switch", json={"action": "HALT_NEW_ORDERS"})
            response = http.post(f"/v1/accounts/{SECOND}/activate")

        assert response.status_code == 409
        assert "rearm" in response.json()["detail"]
        assert state.expected_account_id == "12345678"

    def test_a_failed_return_halts_and_hands_the_terminal_to_the_watchdog(self) -> None:
        real = dataclasses.replace(SECOND_ACCOUNT, trade_mode=AccountTradeMode.REAL)
        app, fake, state, _catalogue = build_switching_app({SECOND: (real, "second-pw")})
        original_login = fake.login
        calls: list[int] = []

        def login(credentials: Mt5Credentials) -> None:
            calls.append(credentials.login)
            if len(calls) > 1:  # the way back fails
                from mt5_bridge.mt5.errors import Mt5ConnectionLost

                raise Mt5ConnectionLost("login failed")
            original_login(credentials)

        fake.login = login  # type: ignore[method-assign]
        with TypedTestClient(app) as http:
            response = http.post(f"/v1/accounts/{SECOND}/activate")

        assert response.status_code == 409
        assert "HALTED" in response.json()["detail"]
        assert state.kill_switch.status().state.value == "HALTED"
        assert state.terminal_watchdog_state.connected is False
        assert fake.terminal_info().connected is False
        assert state.active_account.alias == FIRST

    def test_a_binding_that_cannot_be_recorded_returns_to_the_previous_account(self) -> None:
        app, _fake, state, _catalogue = switching_app()
        switcher = state.account_switcher
        assert switcher is not None

        def broken(**_: object) -> None:
            raise OSError("disk full")

        switcher._store.set = broken  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
        with TypedTestClient(app) as http:
            response = http.post(f"/v1/accounts/{SECOND}/activate")
            account = http.get("/v1/account").json()

        assert (response.status_code, response.json()["code"]) == (409, "AccountSwitchRefused")
        assert "could not be recorded" in response.json()["detail"]
        assert account["login"] == 12345678
        assert state.active_account.alias == FIRST
