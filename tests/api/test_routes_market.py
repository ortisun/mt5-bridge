"""GET /v1/ticks/latest and the trading phase of GET /v1/symbols/{symbol}."""

from decimal import Decimal

from mt5_bridge.mt5.fake_client import FakeMt5Client
from mt5_bridge.mt5.models import TickAggressor

from testkit.app_builder import build_test_app
from testkit.clock import FixedClock
from testkit.fixtures import WINZ25
from testkit.http_client import TypedTestClient

NOW_MS = 1_700_000_000_000


def push_tick(client: FakeMt5Client, *, price: Decimal) -> None:
    client.set_tick(WINZ25, bid=price, ask=price, last=price, volume=Decimal(1))


def test_latest_tick_returns_the_current_quote_not_the_oldest() -> None:
    clock = FixedClock(1_700_000_000_000)
    app, fake_client, _state = build_test_app(clock=clock)
    push_tick(fake_client, price=Decimal(10))
    clock.advance(1)
    push_tick(fake_client, price=Decimal(11))
    with TypedTestClient(app) as http:
        latest = http.get(f"/v1/ticks/latest?symbol={WINZ25}")

    assert latest.status_code == 200
    assert [row["last"] for row in latest.json()] == ["11"]


def test_latest_tick_of_a_symbol_without_quotes_is_empty() -> None:
    app, _fake_client, _state = build_test_app()
    with TypedTestClient(app) as http:
        latest = http.get("/v1/ticks/latest?symbol=NOQUOTE")

    assert latest.status_code == 200
    assert latest.json() == []


def test_a_tick_carries_the_aggressor_the_terminal_marks_and_null_without_one() -> None:
    clock = FixedClock(NOW_MS)
    app, fake_client, _state = build_test_app(clock=clock)
    fake_client.set_tick(
        WINZ25,
        bid=Decimal(10),
        ask=Decimal(11),
        last=Decimal(10),
        volume=Decimal(3),
        aggressor=TickAggressor.SELL,
    )
    with TypedTestClient(app) as http:
        marked = http.get(f"/v1/ticks/latest?symbol={WINZ25}")
        clock.advance(1)
        push_tick(fake_client, price=Decimal(11))
        unmarked = http.get(f"/v1/ticks/latest?symbol={WINZ25}")

    assert [row["aggressor"] for row in marked.json()] == ["SELL"]
    assert [row["aggressor"] for row in unmarked.json()] == [None]


def test_a_tick_carries_the_raw_terminal_flags_and_null_without_them() -> None:
    clock = FixedClock(NOW_MS)
    app, fake_client, _state = build_test_app(clock=clock)
    # LAST | VOLUME | SELL: a deal the seller took.
    fake_client.set_tick(
        WINZ25,
        bid=Decimal(10),
        ask=Decimal(11),
        last=Decimal(10),
        volume=Decimal(3),
        aggressor=TickAggressor.SELL,
        flags=8 | 16 | 64,
    )
    with TypedTestClient(app) as http:
        flagged = http.get(f"/v1/ticks/latest?symbol={WINZ25}")
        clock.advance(1)
        push_tick(fake_client, price=Decimal(11))
        unflagged = http.get(f"/v1/ticks/latest?symbol={WINZ25}")

    assert [row["flags"] for row in flagged.json()] == [88]
    assert [row["flags"] for row in unflagged.json()] == [None]


_SESSION_OPEN_MS = 1_700_060_400_000
"""2023-11-15 15:00:00 UTC = 12:00 America/Sao_Paulo (Wednesday), inside
WINZ25's declared 10:00-17:00 session (testkit.fixtures._b3_equity_sessions)."""


class TestSymbolTradingPhase:
    def test_within_the_session_reports_continuous(self) -> None:
        clock = FixedClock(_SESSION_OPEN_MS)
        app, _fake_client, _state = build_test_app(clock=clock)
        with TypedTestClient(app) as http:
            response = http.get(f"/v1/symbols/{WINZ25}")

        assert response.json()["trading_phase"] == "CONTINUOUS"

    def test_well_outside_the_session_reports_closed(self) -> None:
        clock = FixedClock(NOW_MS)  # 2023-11-14 22:13:20 UTC = 19:13 America/Sao_Paulo
        app, _fake_client, _state = build_test_app(clock=clock)
        with TypedTestClient(app) as http:
            response = http.get(f"/v1/symbols/{WINZ25}")

        assert response.json()["trading_phase"] == "CLOSED"


class TestHealthAuctionCapability:
    def test_defaults_to_unsupported(self) -> None:
        app, _fake_client, _state = build_test_app()
        with TypedTestClient(app) as http:
            response = http.get("/v1/health")

        assert response.json()["auction_participation_supported"] is False

    def test_reflects_an_explicitly_supported_deployment(self) -> None:
        app, _fake_client, _state = build_test_app(auction_participation_supported=True)
        with TypedTestClient(app) as http:
            response = http.get("/v1/health")

        assert response.json()["auction_participation_supported"] is True
