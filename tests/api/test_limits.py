"""GET /v1/limits and GetLimits: the limits loaded at boot, as every new
order is checked against them (plan §107)."""

from decimal import Decimal

import pytest

from mt5_bridge.api.grpc_api.generated import mt5_bridge_pb2 as pb
from mt5_bridge.api.grpc_api.generated import mt5_bridge_pb2_grpc as pb_grpc
from mt5_bridge.core.limits_guard import LimitsConfig
from mt5_bridge.core.position_limits import parse_position_limits

from testkit.app_builder import build_test_app, build_test_app_state
from testkit.contracts import assert_conforms, load_openapi, openapi_schema_validator
from testkit.grpc_client import serve_grpc
from testkit.http_client import TypedTestClient

CONFIGURED = LimitsConfig(
    symbol_allowlist=frozenset({"WINZ26", "WDOF27"}),
    max_volume_per_order=Decimal("5"),
    max_orders_per_minute=12,
    max_open_notional=Decimal("250000.50"),
    max_daily_loss=Decimal("3000"),
)
ROOTS = parse_position_limits('{"WIN": {"max_position": 4}, "WDO": {"max_position": 2}}')


class TestRest:
    def test_the_configured_limits_are_reported_as_loaded(self) -> None:
        app, _fake, _state = build_test_app(limits_config=CONFIGURED, position_limits=ROOTS)
        with TypedTestClient(app) as http:
            response = http.get("/v1/limits")

        assert response.status_code == 200
        assert response.json() == {
            "environment": "demo",
            "symbol_allowlist": ["WDOF27", "WINZ26"],
            "max_volume_per_order": "5",
            "max_orders_per_minute": 12,
            "max_open_notional": "250000.50",
            "max_daily_loss": "3000",
            "position_limits": [
                {"root": "WDO", "max_position": 2},
                {"root": "WIN", "max_position": 4},
            ],
        }

    def test_an_absent_allowlist_and_absent_position_limits_are_null(self) -> None:
        app, _fake, _state = build_test_app()
        with TypedTestClient(app) as http:
            body = http.get("/v1/limits").json()

        assert (body["symbol_allowlist"], body["position_limits"]) == (None, None)

    def test_both_shapes_conform_to_the_contract(self) -> None:
        validator = openapi_schema_validator(load_openapi(), "Limits")
        for limits_config, position_limits in ((CONFIGURED, ROOTS), (None, None)):
            app, _fake, _state = build_test_app(
                limits_config=limits_config, position_limits=position_limits
            )
            with TypedTestClient(app) as http:
                assert_conforms(validator, http.get("/v1/limits").json())


class TestGrpc:
    pytestmark = pytest.mark.asyncio

    async def test_get_limits_reports_the_same_limits(self) -> None:
        state, _fake = build_test_app_state(limits_config=CONFIGURED, position_limits=ROOTS)
        async with serve_grpc(state) as channel:
            limits = await pb_grpc.TradingStub(channel).GetLimits(pb.GetLimitsRequest())

        assert limits.environment == "demo"
        assert list(limits.symbol_allowlist.symbols) == ["WDOF27", "WINZ26"]
        assert (
            limits.max_volume_per_order,
            limits.max_orders_per_minute,
            limits.max_open_notional,
            limits.max_daily_loss,
        ) == ("5", 12, "250000.50", "3000")
        assert [(r.root, r.max_position) for r in limits.position_limits.roots] == [
            ("WDO", 2),
            ("WIN", 4),
        ]

    async def test_absent_limits_are_absent_fields_not_empty_ones(self) -> None:
        state, _fake = build_test_app_state()
        async with serve_grpc(state) as channel:
            limits = await pb_grpc.TradingStub(channel).GetLimits(pb.GetLimitsRequest())

        assert limits.HasField("symbol_allowlist") is False
        assert limits.HasField("position_limits") is False
