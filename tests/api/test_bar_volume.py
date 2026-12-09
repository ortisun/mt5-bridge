"""A bar carries the exchange volume beside the tick volume, on REST, gRPC
and the stream (contract 1.5.0)."""

import pytest

from mt5_bridge.api.grpc_api.generated import mt5_bridge_pb2 as pb
from mt5_bridge.api.grpc_api.generated import mt5_bridge_pb2_grpc as pb_grpc
from mt5_bridge.mt5.fake_client import FakeMt5Client
from mt5_bridge.mt5.models import Timeframe

from testkit.app_builder import build_test_app
from testkit.contracts import assert_conforms, load_openapi, openapi_schema_validator
from testkit.fixtures import WINZ25
from testkit.grpc_client import serve_grpc
from testkit.http_client import TypedTestClient

OPENAPI = load_openapi()
START = 1_700_000_000


def push_two_bars(fake: FakeMt5Client) -> None:
    """One closed M1 bar of 7 ticks and 25 contracts; the next one forms."""
    fake.push_bar(WINZ25, Timeframe.M1, time=START, o=1, h=2, low=1, c=2, volume=7, real_volume=25)
    fake.push_bar(
        WINZ25, Timeframe.M1, time=START + 60, o=2, h=2, low=2, c=2, volume=1, real_volume=1
    )


def test_a_rest_bar_carries_the_exchange_volume() -> None:
    app, fake, _state = build_test_app()
    push_two_bars(fake)

    with TypedTestClient(app) as http:
        body = http.get(
            "/v1/bars",
            params={
                "symbol": WINZ25,
                "timeframe": "M1",
                "from_epoch": START,
                "to_epoch": START + 60,
            },
        ).json()

    validator = openapi_schema_validator(OPENAPI, "Bar")
    for bar in body["bars"]:
        assert_conforms(validator, bar)
    assert [(b["volume"], b["real_volume"]) for b in body["bars"]] == [("7", "25")]


@pytest.mark.asyncio
async def test_an_rpc_bar_carries_the_exchange_volume() -> None:
    _app, fake, state = build_test_app()
    push_two_bars(fake)

    async with serve_grpc(state) as channel:
        page = await pb_grpc.MarketDataStub(channel).ListBars(
            pb.ListBarsRequest(
                symbol=WINZ25,
                timeframe=pb.TIMEFRAME_M1,
                from_epoch=START,
                to_epoch=START + 60,
            )
        )

    assert [(b.volume, b.real_volume) for b in page.bars] == [("7", "25")]


def test_a_streamed_bar_carries_the_exchange_volume() -> None:
    app, fake, _state = build_test_app()
    push_two_bars(fake)

    with TypedTestClient(app) as http:
        with http.websocket_connect("/v1/stream") as ws:
            ws.send_json(
                {"op": "subscribe", "channel": "bars", "symbols": [WINZ25], "timeframe": "M1"}
            )
            payload = ws.receive_json()["unmapped"]["payload"]

    assert (payload["volume"], payload["real_volume"]) == ("7", "25")
