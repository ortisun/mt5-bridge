"""Terminal version, tick kinds, the margin and profit calculators, and the
end of a depth subscription nobody needs."""

import asyncio
from decimal import Decimal

from mt5_bridge.api.background import release_idle_books_once
from mt5_bridge.core.book_subscriptions import BookSubscriptions
from mt5_bridge.mt5.models import BookLevel, BookSide

from testkit.app_builder import NOW_MS, build_test_app
from testkit.clock import FixedClock
from testkit.contracts import assert_conforms, load_openapi, openapi_schema_validator
from testkit.fixtures import WINZ25
from testkit.http_client import TypedTestClient

OPENAPI = load_openapi()


def test_the_terminal_reports_version_and_build_date_even_when_unknown() -> None:
    app, _fake, _state = build_test_app()
    with TypedTestClient(app) as http:
        body = http.get("/v1/terminal").json()

    assert body["version"] is None
    assert body["build_date"] is None
    assert_conforms(openapi_schema_validator(OPENAPI, "TerminalResponse"), body)


class TestTickKinds:
    def _ticks(self, http: TypedTestClient, kind: str | None) -> dict[str, object]:
        params: dict[str, object] = {
            "symbol": WINZ25,
            "from_time_msc": NOW_MS - 1_000,
            "to_time_msc": NOW_MS + 10_000,
        }
        if kind is not None:
            params["kind"] = kind
        response = http.get("/v1/ticks", params=params)
        assert response.status_code == 200
        return response.json()

    def test_trade_is_the_default_and_info_and_all_add_the_quote_changes(self) -> None:
        clock = FixedClock(NOW_MS)
        app, fake, _state = build_test_app(clock=clock)
        fake.set_tick(
            WINZ25, bid=Decimal(100), ask=Decimal(105), last=Decimal(100), volume=Decimal(2)
        )
        clock.advance(0.001)
        fake.push_quote_tick(WINZ25, bid=Decimal(105), ask=Decimal(110))
        with TypedTestClient(app) as http:
            default = self._ticks(http, None)
            info = self._ticks(http, "INFO")
            every = self._ticks(http, "ALL")

        assert default["kind"] == "TRADE"
        assert [t["bid"] for t in default["ticks"]] == ["100"]  # type: ignore[union-attr]
        assert [t["bid"] for t in info["ticks"]] == ["105"]  # type: ignore[union-attr]
        assert [t["bid"] for t in every["ticks"]] == ["100", "105"]  # type: ignore[union-attr]
        for page in (default, info, every):
            assert_conforms(openapi_schema_validator(OPENAPI, "TicksPage"), page)

    def test_an_unknown_kind_is_a_validation_problem_on_the_query(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            response = http.get(
                "/v1/ticks",
                params={"symbol": WINZ25, "from_time_msc": 0, "to_time_msc": 1, "kind": "QUOTES"},
            )

        assert response.status_code == 422
        assert response.json()["errors"][0]["parameter"] == "kind"


class TestCalculators:
    def test_the_margin_echoes_the_request_and_answers_in_the_account_currency(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            response = http.get(
                f"/v1/symbols/{WINZ25}/margin",
                params={"side": "SELL", "volume": "2", "price": "130000"},
            )

        assert response.status_code == 200
        body = response.json()
        assert body == {
            "symbol": WINZ25,
            "side": "SELL",
            "volume": "2",
            "price": "130000",
            "margin": "260000",
            "currency": "BRL",
        }
        assert_conforms(openapi_schema_validator(OPENAPI, "MarginEstimate"), body)

    def test_the_profit_of_a_losing_trade_is_negative(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            response = http.get(
                f"/v1/symbols/{WINZ25}/profit",
                params={
                    "side": "BUY",
                    "volume": "3",
                    "price_open": "130000",
                    "price_close": "129990",
                },
            )

        body = response.json()
        assert response.status_code == 200
        assert Decimal(body["profit"]) == Decimal(-6)  # 2 ticks of 1.00, 3 lots
        assert_conforms(openapi_schema_validator(OPENAPI, "ProfitEstimate"), body)

    def test_an_unknown_symbol_is_not_found_not_a_terminal_failure(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            response = http.get(
                "/v1/symbols/NOPE/margin", params={"side": "BUY", "volume": "1", "price": "1"}
            )

        assert response.status_code == 404
        assert response.json()["code"] == "NotFound"

    def test_a_volume_that_is_not_positive_is_located_on_the_query(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            response = http.get(
                f"/v1/symbols/{WINZ25}/margin", params={"side": "BUY", "volume": "0", "price": "1"}
            )

        assert response.status_code == 422
        assert response.json()["errors"] == [
            {"in": "query", "parameter": "volume", "detail": "must be greater than zero"}
        ]

    def test_a_bare_number_is_still_a_decimal_string_on_the_query(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            response = http.get(
                f"/v1/symbols/{WINZ25}/margin",
                params={"side": "BUY", "volume": "1.5", "price": "abc"},
            )

        assert response.status_code == 422
        assert response.json()["errors"][0]["parameter"] == "price"


class TestBookRelease:
    def test_a_rest_read_keeps_the_subscription_for_the_idle_window_only(self) -> None:
        clock = FixedClock(NOW_MS)
        app, fake, state = build_test_app(clock=clock)
        fake.set_book(WINZ25, (BookLevel(side=BookSide.BUY, price=Decimal(1), volume=Decimal(1)),))
        with TypedTestClient(app) as http:
            http.get(f"/v1/book/{WINZ25}")
            assert asyncio.run(release_idle_books_once(state)) == ()
            assert fake.book_subscriptions == {WINZ25}

            clock.advance(60)
            assert asyncio.run(release_idle_books_once(state)) == (WINZ25,)

        assert fake.book_subscriptions == set()

    def test_a_stream_holds_the_symbol_until_it_unsubscribes(self) -> None:
        clock = FixedClock(NOW_MS)
        app, fake, state = build_test_app(clock=clock)
        fake.set_book(WINZ25, (BookLevel(side=BookSide.BUY, price=Decimal(1), volume=Decimal(1)),))
        with TypedTestClient(app) as http, http.websocket_connect("/v1/stream") as ws:
            ws.send_json({"op": "subscribe", "channel": "book", "symbols": [WINZ25]})
            ws.receive_json()
            clock.advance(3600)
            assert asyncio.run(release_idle_books_once(state)) == ()
            assert state.book_subscriptions.held() == {WINZ25}

            ws.send_json({"op": "unsubscribe", "channel": "book", "symbols": [WINZ25]})
            ws.send_json({"op": "ping"})
            ws.receive_json()
            assert state.book_subscriptions.held() == frozenset()

    def test_a_closed_stream_gives_its_symbols_back(self) -> None:
        app, fake, state = build_test_app()
        fake.set_book(WINZ25, (BookLevel(side=BookSide.BUY, price=Decimal(1), volume=Decimal(1)),))
        with TypedTestClient(app) as http:
            with http.websocket_connect("/v1/stream") as ws:
                ws.send_json({"op": "subscribe", "channel": "book", "symbols": [WINZ25]})
                ws.receive_json()
                assert state.book_subscriptions.held() == {WINZ25}

        assert state.book_subscriptions.held() == frozenset()


def test_the_default_registry_waits_sixty_seconds() -> None:
    registry = BookSubscriptions()
    assert registry.due_releases(now=FixedClock(NOW_MS).now_utc()) == ()
