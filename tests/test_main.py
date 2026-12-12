"""main.boot(): the exact composition root, exercised with the fake backend."""

import sys
from decimal import Decimal
from pathlib import Path

import pytest

from mt5_bridge.accounts import InMemoryAccountCatalogue
from mt5_bridge.api.app import create_app
from mt5_bridge.api.grpc_api.server import GrpcServeOptions
from mt5_bridge.clock import SystemClock
from mt5_bridge.core.kill_switch import KillSwitchState
from mt5_bridge.core.supervisor import AccountBindingMismatch
from mt5_bridge.main import (
    LIMIT_ENV_VARS,
    ServeOptions,
    boot,
    build_mt5_client,
    grpc_serve_options,
    load_limits,
    resolve_terminal_connection,
    serve_options,
)
from mt5_bridge.mt5.models import Mt5Credentials, PositionAccounting, TerminalAttachment
from mt5_bridge.mt5.terminal_time import ServerWallClockTerminal
from mt5_bridge.secrets import InMemorySecretReader

from testkit.http_client import TypedTestClient


def env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    base = {
        "MT5_BRIDGE_CLIENT_BACKEND": "fake",
        "MT5_BRIDGE_DB_PATH": str(tmp_path / "bridge.db"),
    }
    base.update(overrides)
    return base


NO_SECRETS = InMemorySecretReader()


def test_boot_wires_a_working_application(tmp_path: Path) -> None:
    result = boot(env(tmp_path), NO_SECRETS)
    try:
        app = create_app(result.state)
        with TypedTestClient(app) as http:
            response = http.get("/v1/health")
        assert response.status_code == 200
        assert response.json()["kill_switch_state"] == KillSwitchState.NORMAL.value
    finally:
        result.state.worker.stop()


def test_boot_with_no_prior_orders_reconciles_nothing(tmp_path: Path) -> None:
    result = boot(env(tmp_path), NO_SECRETS)
    try:
        assert result.reconciled_resolved == ()
        assert result.reconciled_unknown == ()
    finally:
        result.state.worker.stop()


def test_boot_rejects_a_mismatched_position_accounting_expectation(tmp_path: Path) -> None:
    from mt5_bridge.core.supervisor import NettingModeMismatch

    with pytest.raises(NettingModeMismatch):
        boot(
            env(tmp_path, MT5_BRIDGE_POSITION_ACCOUNTING=PositionAccounting.HEDGING.value),
            NO_SECRETS,
        )


def test_boot_reads_the_position_limits(tmp_path: Path) -> None:
    result = boot(
        env(tmp_path, MT5_BRIDGE_POSITION_LIMITS='{"WIN": {"max_position": 2}}'), NO_SECRETS
    )
    try:
        limits = result.state.order_service.position_limits
        assert limits is not None
        assert limits.root_of("WINZ26") == "WIN"
    finally:
        result.state.worker.stop()


def test_boot_wires_the_daily_loss_latch(tmp_path: Path) -> None:
    result = boot(env(tmp_path, MT5_BRIDGE_MAX_DAILY_LOSS="1234"), NO_SECRETS)
    try:
        state = result.state
        assert state.daily_loss_latch is not None
        assert state.daily_loss_latch.max_daily_loss == Decimal(1234)
        assert state.equity_tracker.trading_day == state.trading_day_policy.trading_day(
            state.clock.now_utc()
        )
    finally:
        result.state.worker.stop()


def test_a_dead_man_lease_survives_a_restart(tmp_path: Path) -> None:
    first = boot(env(tmp_path), NO_SECRETS)
    try:
        with TypedTestClient(create_app(first.state)) as http:
            assert http.post("/v1/heartbeat").status_code == 204
    finally:
        first.state.worker.stop()

    second = boot(env(tmp_path), NO_SECRETS)
    try:
        assert second.state.dead_man_switch.armed
    finally:
        second.state.worker.stop()


def test_boot_refuses_malformed_position_limits(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="MT5_BRIDGE_POSITION_LIMITS"):
        boot(env(tmp_path, MT5_BRIDGE_POSITION_LIMITS='{"WIN": 2}'), NO_SECRETS)


def test_boot_rejects_an_unknown_client_backend(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown MT5_BRIDGE_CLIENT_BACKEND"):
        boot(env(tmp_path, MT5_BRIDGE_CLIENT_BACKEND="quantum"), NO_SECRETS)


@pytest.mark.skipif(sys.platform == "win32", reason="the real backend is available on Windows")
def test_real_backend_off_windows_fails_clearly(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="requires Windows"):
        boot(env(tmp_path, MT5_BRIDGE_CLIENT_BACKEND="real"), NO_SECRETS)


def test_boot_refuses_an_account_other_than_the_expected_login(tmp_path: Path) -> None:
    with pytest.raises(AccountBindingMismatch, match="login"):
        boot(env(tmp_path, MT5_BRIDGE_EXPECTED_LOGIN="42"), NO_SECRETS)


LIVE_LIMITS = {
    "MT5_BRIDGE_ENVIRONMENT": "live",
    "MT5_BRIDGE_SYMBOL_ALLOWLIST": "WINZ26,WDOF27",
    "MT5_BRIDGE_MAX_VOLUME_PER_ORDER": "2",
    "MT5_BRIDGE_MAX_ORDERS_PER_MINUTE": "10",
    "MT5_BRIDGE_MAX_OPEN_NOTIONAL": "300000",
    "MT5_BRIDGE_MAX_DAILY_LOSS": "2000",
    "MT5_BRIDGE_MAX_MARGIN_RATIO": "0.5",
    "MT5_BRIDGE_POSITION_LIMITS": '{"WIN": {"max_position": 2}, "WDO": {"max_position": 1}}',
}


def test_boot_refuses_a_demo_account_for_the_live_environment(tmp_path: Path) -> None:
    with pytest.raises(AccountBindingMismatch, match="trade mode"):
        boot(env(tmp_path, **LIVE_LIMITS), NO_SECRETS)


class TestLiveLimits:
    """A live bridge starts only with every limit set and every allowlisted
    symbol capped; the check runs before the terminal is reached."""

    @pytest.mark.parametrize("name", sorted(LIMIT_ENV_VARS))
    def test_a_limit_left_to_its_default_refuses_to_boot(self, tmp_path: Path, name: str) -> None:
        overrides = {key: value for key, value in LIVE_LIMITS.items() if key != name}
        with pytest.raises(RuntimeError, match=f"missing: {name}$"):
            boot(env(tmp_path, **overrides), NO_SECRETS)

    def test_a_blank_limit_counts_as_missing(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="MT5_BRIDGE_MAX_DAILY_LOSS"):
            boot(env(tmp_path, **{**LIVE_LIMITS, "MT5_BRIDGE_MAX_DAILY_LOSS": "  "}), NO_SECRETS)

    def test_an_allowlisted_symbol_of_no_capped_root_refuses_to_boot(self, tmp_path: Path) -> None:
        overrides = {**LIVE_LIMITS, "MT5_BRIDGE_SYMBOL_ALLOWLIST": "WINZ26,DI1F28,WDOF27"}
        with pytest.raises(RuntimeError, match="covers DI1F28$"):
            boot(env(tmp_path, **overrides), NO_SECRETS)

    def test_a_hedging_account_refuses_to_boot(self, tmp_path: Path) -> None:
        overrides = {**LIVE_LIMITS, "MT5_BRIDGE_POSITION_ACCOUNTING": "HEDGING"}
        with pytest.raises(RuntimeError, match="only on a NETTING account"):
            boot(env(tmp_path, **overrides), NO_SECRETS)

    def test_demo_keeps_its_defaults(self, tmp_path: Path) -> None:
        loaded = load_limits(env(tmp_path), environment="demo")

        assert loaded.config.max_daily_loss == Decimal(50000)
        assert (loaded.config.symbol_allowlist, loaded.position_limits) == (None, None)

    def test_every_limit_set_passes(self, tmp_path: Path) -> None:
        loaded = load_limits(env(tmp_path, **LIVE_LIMITS), environment="live")

        assert loaded.config.symbol_allowlist == frozenset({"WINZ26", "WDOF27"})
        assert loaded.config.max_orders_per_minute == 10
        assert loaded.position_limits is not None


class TestLimitValues:
    @pytest.mark.parametrize("raw", ["0", "-1", "abc", "NaN", "Infinity"])
    @pytest.mark.parametrize(
        "name",
        [
            "MT5_BRIDGE_MAX_VOLUME_PER_ORDER",
            "MT5_BRIDGE_MAX_ORDERS_PER_MINUTE",
            "MT5_BRIDGE_MAX_OPEN_NOTIONAL",
            "MT5_BRIDGE_MAX_DAILY_LOSS",
        ],
    )
    def test_a_limit_not_above_zero_refuses_to_boot(
        self, tmp_path: Path, name: str, raw: str
    ) -> None:
        with pytest.raises(ValueError, match=f"{name} must be a number above zero"):
            boot(env(tmp_path, **{name: raw}), NO_SECRETS)

    @pytest.mark.parametrize("raw", ["0", "-0.1", "1.5", "abc"])
    def test_a_margin_ratio_outside_zero_to_one_refuses_to_boot(
        self, tmp_path: Path, raw: str
    ) -> None:
        with pytest.raises(ValueError, match="MT5_BRIDGE_MAX_MARGIN_RATIO"):
            boot(env(tmp_path, MT5_BRIDGE_MAX_MARGIN_RATIO=raw), NO_SECRETS)

    def test_an_unset_margin_ratio_is_no_cap_outside_live(self, tmp_path: Path) -> None:
        assert load_limits(env(tmp_path), environment="demo").config.max_margin_ratio is None
        assert load_limits(
            env(tmp_path, MT5_BRIDGE_MAX_MARGIN_RATIO="1"), environment="demo"
        ).config.max_margin_ratio == Decimal(1)

    def test_a_fractional_order_rate_refuses_to_boot(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="whole number"):
            boot(env(tmp_path, MT5_BRIDGE_MAX_ORDERS_PER_MINUTE="2.5"), NO_SECRETS)


def test_without_a_terminal_secret_the_bridge_attaches_to_the_logged_in_terminal() -> None:
    connection = resolve_terminal_connection(
        {
            "MT5_BRIDGE_EXPECTED_LOGIN": "123",
            "MT5_BRIDGE_EXPECTED_SERVER": "Broker-DEMO",
            "MT5_BRIDGE_TERMINAL_PATH": r"C:\MT5\terminal64.exe",
        },
        NO_SECRETS,
    )

    assert connection == TerminalAttachment(path=r"C:\MT5\terminal64.exe")


def test_attaching_requires_an_expected_login() -> None:
    with pytest.raises(RuntimeError, match="MT5_BRIDGE_EXPECTED_LOGIN"):
        resolve_terminal_connection({"MT5_BRIDGE_EXPECTED_SERVER": "Broker-DEMO"}, NO_SECRETS)


def test_a_terminal_secret_logs_the_terminal_in_explicitly() -> None:
    reader = InMemorySecretReader(
        {"terminal": {"login": "123", "password": "pw", "server": "Broker-DEMO"}}
    )
    connection = resolve_terminal_connection({"MT5_BRIDGE_TERMINAL_PATH": "t.exe"}, reader)
    assert connection == Mt5Credentials(
        login=123, password="pw", server="Broker-DEMO", path="t.exe"
    )


def test_a_partial_terminal_secret_is_refused() -> None:
    reader = InMemorySecretReader({"terminal": {"login": "123", "server": "S"}})
    with pytest.raises(RuntimeError, match="login, password and server"):
        resolve_terminal_connection({}, reader)


def test_boot_without_an_injected_reader_reads_the_environment(tmp_path: Path) -> None:
    result = boot(env(tmp_path))
    try:
        app = create_app(result.state)
        with TypedTestClient(app) as http:
            response = http.get("/v1/health")
        assert response.status_code == 200
    finally:
        result.state.worker.stop()


def test_attaching_requires_an_expected_server() -> None:
    with pytest.raises(RuntimeError, match="MT5_BRIDGE_EXPECTED_SERVER"):
        resolve_terminal_connection({"MT5_BRIDGE_EXPECTED_LOGIN": "123"}, NO_SECRETS)


def test_boot_refuses_a_server_other_than_the_expected_one(tmp_path: Path) -> None:
    with pytest.raises(AccountBindingMismatch, match="server"):
        boot(env(tmp_path, MT5_BRIDGE_EXPECTED_SERVER="Other-DEMO"), NO_SECRETS)


def test_the_bridge_serves_plain_http_by_default() -> None:
    assert serve_options({}) == ServeOptions(
        host="127.0.0.1", port=8765, certfile=None, keyfile=None
    )


def test_a_bind_with_both_tls_files_serves_tls() -> None:
    options = serve_options(
        {
            "MT5_BRIDGE_HOST": "192.168.64.2",
            "MT5_BRIDGE_PORT": "9000",
            "MT5_BRIDGE_TLS_CERTFILE": "cert.pem",
            "MT5_BRIDGE_TLS_KEYFILE": "key.pem",
        }
    )

    assert options == ServeOptions(
        host="192.168.64.2", port=9000, certfile="cert.pem", keyfile="key.pem"
    )


def test_a_non_loopback_bind_without_tls_serves_plain_http() -> None:
    """TLS is optional for any host, never mandatory (2026-09-29 user decision)."""
    options = serve_options({"MT5_BRIDGE_HOST": "192.168.64.2"})
    assert options == ServeOptions(host="192.168.64.2", port=8765, certfile=None, keyfile=None)


def test_tls_needs_both_files() -> None:
    with pytest.raises(RuntimeError, match="both"):
        serve_options({"MT5_BRIDGE_TLS_CERTFILE": "cert.pem"})


def test_a_declared_server_time_zone_wraps_the_terminal_client() -> None:
    client = build_mt5_client(
        env={"MT5_BRIDGE_TERMINAL_TIME_ZONE": "America/Sao_Paulo"},
        clock=SystemClock(),
        secrets=NO_SECRETS,
    )

    assert isinstance(client, ServerWallClockTerminal)


def test_without_a_declared_zone_terminal_epochs_are_taken_as_utc() -> None:
    client = build_mt5_client(env={}, clock=SystemClock(), secrets=NO_SECRETS)

    assert not isinstance(client, ServerWallClockTerminal)


def test_an_unknown_server_time_zone_stops_boot(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="time zone"):
        boot(env(tmp_path, MT5_BRIDGE_TERMINAL_TIME_ZONE="Mars/Olympus_Mons"), NO_SECRETS)


def test_an_unknown_trading_day_time_zone_stops_boot(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="time zone"):
        boot(env(tmp_path, MT5_BRIDGE_TRADING_DAY_TIME_ZONE="Mars/Olympus_Mons"), NO_SECRETS)


class TestDailyLossBaselineWiring:
    """Audit F1, exercised through the real composition root: a restart
    (a second `boot()` against the same on-disk database) must not silently
    reset the daily-loss baseline, and an account mismatch must fail closed."""

    def test_a_same_day_restart_reuses_the_persisted_baseline_not_a_fresh_one(
        self, tmp_path: Path
    ) -> None:
        # The fake demo account's equity is a fixed 0 (main._demo_account),
        # so the numeric retention behavior itself is covered end to end by
        # test_daily_loss_baseline.py; this proves the *wiring*: a second
        # boot of the same account, same day, must resolve against the row
        # the first boot wrote rather than flagging a false account mismatch.
        first = boot(env(tmp_path), NO_SECRETS)
        try:
            assert first.state.equity_tracker.evidence_unavailable_reason is None
            assert first.state.equity_tracker.session_start_equity == Decimal(0)
        finally:
            first.state.worker.stop()

        second = boot(env(tmp_path), NO_SECRETS)
        try:
            assert second.state.equity_tracker.evidence_unavailable_reason is None
            assert second.state.equity_tracker.session_start_equity == Decimal(0)
        finally:
            second.state.worker.stop()

    def test_a_baseline_bound_to_a_different_account_fails_closed(self, tmp_path: Path) -> None:
        from mt5_bridge.core.daily_loss_baseline import DailyLossBaseline, TradingDayPolicy
        from mt5_bridge.core.database import BridgeDatabase

        bridge_env = env(tmp_path)
        seed_db = BridgeDatabase(bridge_env["MT5_BRIDGE_DB_PATH"])
        DailyLossBaseline(seed_db).resolve(
            account_id="some-other-account",
            trading_day_policy=TradingDayPolicy("America/Sao_Paulo"),
            now=SystemClock().now_utc(),
            current_equity=Decimal(1000),
        )
        seed_db.close()

        result = boot(bridge_env, NO_SECRETS)
        try:
            assert result.state.equity_tracker.evidence_unavailable_reason is not None
            assert "some-other-account" in result.state.equity_tracker.evidence_unavailable_reason
        finally:
            result.state.worker.stop()


class TestLogSecretsCollectedAtBoot:
    def test_the_fake_backend_holds_no_terminal_password(self, tmp_path: Path) -> None:
        reader = InMemorySecretReader(
            {"terminal": {"login": "1", "password": "term-pw", "server": "Broker-DEMO"}}
        )
        result = boot(env(tmp_path), reader)
        try:
            assert result.log_secrets == frozenset()
        finally:
            result.state.worker.stop()


def test_grpc_is_not_served_unless_a_port_is_set() -> None:
    assert grpc_serve_options({}, serve_options({})) is None


def test_the_grpc_listener_uses_the_http_host_and_certificate_pair() -> None:
    env = {
        "MT5_BRIDGE_HOST": "10.0.0.5",
        "MT5_BRIDGE_GRPC_PORT": "8766",
        "MT5_BRIDGE_TLS_CERTFILE": "cert.pem",
        "MT5_BRIDGE_TLS_KEYFILE": "key.pem",
    }

    options = grpc_serve_options(env, serve_options(env))

    assert options == GrpcServeOptions(
        host="10.0.0.5", port=8766, certfile="cert.pem", keyfile="key.pem"
    )


def test_the_grpc_listener_can_bind_its_own_host() -> None:
    env = {"MT5_BRIDGE_GRPC_PORT": "8766", "MT5_BRIDGE_GRPC_HOST": "127.0.0.2"}

    options = grpc_serve_options(env, serve_options(env))

    assert options is not None
    assert (options.host, options.port) == ("127.0.0.2", 8766)


@pytest.mark.parametrize("port", ["8765", "0", "70000"], ids=["the-http-port", "zero", "too-big"])
def test_an_unusable_grpc_port_stops_startup(port: str) -> None:
    env = {"MT5_BRIDGE_GRPC_PORT": port}

    with pytest.raises(RuntimeError, match="MT5_BRIDGE_GRPC_PORT"):
        grpc_serve_options(env, serve_options(env))


class TestBootWithAnAccountCatalogue:
    def catalogue(self) -> InMemoryAccountCatalogue:
        return InMemoryAccountCatalogue(
            {
                "main": Mt5Credentials(login=111, password="main-pw", server="Demo"),
                "other": Mt5Credentials(login=222, password="other-pw", server="Demo"),
            }
        )

    def test_the_first_boot_logs_in_to_the_configured_account(self, tmp_path: Path) -> None:
        result = boot(
            env(tmp_path, MT5_BRIDGE_ACCOUNT="main"), NO_SECRETS, catalogue=self.catalogue()
        )
        try:
            assert result.state.expected_account_id == "111"
            assert result.state.active_account.alias == "main"
            assert result.state.account_switcher is not None
            assert "main-pw" in result.log_secrets
        finally:
            result.state.worker.stop()

    def test_a_restart_stays_on_the_account_last_activated(self, tmp_path: Path) -> None:
        import asyncio

        catalogue = self.catalogue()
        first = boot(env(tmp_path, MT5_BRIDGE_ACCOUNT="main"), NO_SECRETS, catalogue=catalogue)
        try:
            switcher = first.state.account_switcher
            assert switcher is not None
            assert asyncio.run(switcher.activate("other")).switched is True
        finally:
            first.state.worker.stop()
            first.state.journal.db.close()

        second = boot(env(tmp_path, MT5_BRIDGE_ACCOUNT="main"), NO_SECRETS, catalogue=catalogue)
        try:
            assert second.state.expected_account_id == "222"
            assert second.state.equity_tracker.evidence_unavailable_reason is None
        finally:
            second.state.worker.stop()

    def test_an_alias_the_catalogue_lacks_refuses_to_boot(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="no account 'nobody'"):
            boot(env(tmp_path, MT5_BRIDGE_ACCOUNT="nobody"), NO_SECRETS, catalogue=self.catalogue())

    def test_a_first_boot_without_an_account_refuses(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="MT5_BRIDGE_ACCOUNT"):
            boot(env(tmp_path), NO_SECRETS, catalogue=self.catalogue())


class TestSecretBackend:
    def test_env_is_the_default_and_has_no_catalogue(self) -> None:
        from mt5_bridge.main import account_catalogue_from_env

        assert account_catalogue_from_env({}) is None
        assert account_catalogue_from_env({"MT5_BRIDGE_SECRET_BACKEND": "env"}) is None

    def test_openbao_needs_an_address(self) -> None:
        from mt5_bridge.main import account_catalogue_from_env

        with pytest.raises(RuntimeError, match="MT5_BRIDGE_OPENBAO_ADDR"):
            account_catalogue_from_env({"MT5_BRIDGE_SECRET_BACKEND": "openbao"})

    def test_openbao_hands_its_token_to_the_log_redaction(self) -> None:
        from mt5_bridge.main import account_catalogue_from_env

        source = account_catalogue_from_env(
            {
                "MT5_BRIDGE_SECRET_BACKEND": "openbao",
                "MT5_BRIDGE_OPENBAO_ADDR": "https://bao.internal:8200",
                "MT5_BRIDGE_OPENBAO_TOKEN": "s.bao-token",
            }
        )

        assert source is not None
        assert source.secrets == {"s.bao-token"}

    def test_an_unknown_backend_is_refused(self) -> None:
        from mt5_bridge.main import account_catalogue_from_env

        with pytest.raises(ValueError, match="vault"):
            account_catalogue_from_env({"MT5_BRIDGE_SECRET_BACKEND": "vault"})


class TestARotatedSecret:
    def test_a_secret_that_now_names_another_login_refuses_to_boot(self, tmp_path: Path) -> None:
        catalogue = InMemoryAccountCatalogue(
            {"main": Mt5Credentials(login=111, password="pw", server="Demo")}
        )
        first = boot(env(tmp_path, MT5_BRIDGE_ACCOUNT="main"), NO_SECRETS, catalogue=catalogue)
        first.state.worker.stop()
        first.state.journal.db.close()
        catalogue.accounts["main"] = Mt5Credentials(login=333, password="pw", server="Demo")

        with pytest.raises(RuntimeError, match="MT5_BRIDGE_ACCOUNT_REBIND=main"):
            boot(env(tmp_path, MT5_BRIDGE_ACCOUNT="main"), NO_SECRETS, catalogue=catalogue)

        accepted = boot(
            env(tmp_path, MT5_BRIDGE_ACCOUNT="main", MT5_BRIDGE_ACCOUNT_REBIND="main"),
            NO_SECRETS,
            catalogue=catalogue,
        )
        try:
            assert accepted.state.expected_account_id == "333"
        finally:
            accepted.state.worker.stop()
