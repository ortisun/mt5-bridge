"""Position limit per contract root: the worst case of each side, counting
open positions and every order still in flight."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from mt5_bridge.core.daily_loss_baseline import TradingDayPolicy
from mt5_bridge.core.oms_state import BridgeOrderState
from mt5_bridge.core.order_journal import JournalEntry
from mt5_bridge.core.position_limits import (
    PositionLimits,
    RootLimit,
    WorkingOrder,
    order_size_fault,
    parse_position_limits,
    position_limit_fault,
    traded_today_fault,
    window_fault,
    working_orders,
)
from mt5_bridge.mt5.models import (
    DealEntry,
    FillingMode,
    Mt5Deal,
    Mt5Order,
    Mt5OrderState,
    Mt5Position,
    OrderSide,
    OrderType,
    TimeInForce,
)

LIMITS = PositionLimits({"WIN": RootLimit(max_position=Decimal(2))})
BUY, SELL = OrderSide.BUY, OrderSide.SELL


def position(symbol: str, side: OrderSide, volume: int, ticket: int = 1) -> Mt5Position:
    return Mt5Position(
        ticket=ticket,
        symbol=symbol,
        side=side,
        volume=Decimal(volume),
        price_open=Decimal(100),
        price_current=Decimal(100),
        swap=Decimal(0),
        profit=Decimal(0),
        time_open=0,
        magic=0,
        comment="",
    )


def working(symbol: str, side: OrderSide, volume: int) -> WorkingOrder:
    return WorkingOrder(symbol=symbol, side=side, volume=Decimal(volume))


def fault(
    side: OrderSide,
    volume: int,
    *,
    symbol: str = "WINZ26",
    positions: tuple[Mt5Position, ...] = (),
    orders: tuple[WorkingOrder, ...] = (),
    hedging: bool = False,
) -> str | None:
    return position_limit_fault(
        LIMITS,
        symbol=symbol,
        side=side,
        volume=Decimal(volume),
        positions=positions,
        working=orders,
        hedging=hedging,
    )


class TestRoots:
    @pytest.mark.parametrize("symbol", ["WIN", "WINZ26", "WING27", "WINF30"])
    def test_a_root_covers_itself_and_its_dated_contracts(self, symbol: str) -> None:
        assert LIMITS.root_of(symbol) == "WIN"

    @pytest.mark.parametrize("symbol", ["WDOZ26", "WINZ6", "WINA26", "WIN$N", "WINZ26X", "PETR4"])
    def test_anything_else_is_not_covered(self, symbol: str) -> None:
        assert LIMITS.root_of(symbol) is None


class TestNetting:
    def test_the_third_buy_of_one_over_a_limit_of_two_is_refused(self) -> None:
        """Probe P2 of the risk audit: thirty market buys of one all filled."""
        long_two = (position("WINZ26", BUY, 2),)

        assert fault(BUY, 1, positions=(position("WINZ26", BUY, 1),)) is None
        refused = fault(BUY, 1, positions=long_two)

        assert refused is not None
        assert "WIN" in refused and "3" in refused and "2" in refused

    def test_working_buys_count_as_if_they_filled(self) -> None:
        assert fault(BUY, 1, orders=(working("WINZ26", BUY, 2),)) is not None

    def test_a_sell_nets_against_a_long_position(self) -> None:
        long_two = (position("WINZ26", BUY, 2),)

        assert fault(SELL, 4, positions=long_two) is None  # worst case short 2
        assert fault(SELL, 5, positions=long_two) is not None  # worst case short 3

    def test_working_sells_are_not_offset_by_working_buys(self) -> None:
        """The worst case of a side assumes the other side's orders never fill."""
        orders = (working("WINZ26", BUY, 2), working("WINZ26", SELL, 2))

        assert fault(SELL, 1, orders=orders) is not None

    def test_every_contract_of_the_root_counts_together(self) -> None:
        """A roll: long 2 on the old contract, a buy on the new one."""
        assert fault(BUY, 1, symbol="WING27", positions=(position("WINZ26", BUY, 2),)) is not None

    def test_an_order_that_lowers_an_excess_is_allowed(self) -> None:
        """A limit lowered below the held position must not trap it."""
        assert fault(SELL, 1, positions=(position("WINZ26", BUY, 5),)) is None

    def test_contracts_of_one_root_do_not_net_against_each_other(self) -> None:
        """A netting account nets per symbol: mid-roll, long December and short
        February are two positions, and the short side is already full."""
        positions = (
            position("WINZ26", BUY, 2, ticket=1),
            position("WING27", SELL, 2, ticket=2),
        )

        assert fault(SELL, 2, symbol="WING27", positions=positions) is not None
        assert fault(SELL, 2, symbol="WINZ26", positions=positions) is None  # closes December
        assert fault(SELL, 3, symbol="WINZ26", positions=positions) is not None
        assert fault(BUY, 2, symbol="WING27", positions=positions) is None  # closes the short

    def test_an_order_that_does_not_raise_its_side_goes_even_above_the_limit(self) -> None:
        """Long 5 on one contract over a limit of 1; a buy that closes a short
        on another contract does not add to the long side."""
        positions = (
            position("WINZ26", BUY, 5, ticket=1),
            position("WING27", SELL, 1, ticket=2),
        )

        assert fault(BUY, 1, symbol="WING27", positions=positions) is None
        assert fault(BUY, 2, symbol="WING27", positions=positions) is not None

    def test_other_roots_do_not_count(self) -> None:
        assert fault(BUY, 2, positions=(position("WDOZ26", BUY, 9),)) is None


class TestHedging:
    def test_opposite_positions_do_not_offset(self) -> None:
        """On a hedging account an opposite order without a ticket opens a
        second position: the limit holds per side."""
        positions = (position("WINZ26", BUY, 2, ticket=1), position("WINZ26", SELL, 2, ticket=2))

        assert fault(BUY, 1, positions=positions, hedging=True) is not None
        assert fault(SELL, 1, positions=positions, hedging=True) is not None

    def test_a_first_position_on_each_side_fits(self) -> None:
        positions = (position("WINZ26", BUY, 2),)

        assert fault(SELL, 2, positions=positions, hedging=True) is None


class TestWorkingOrders:
    def test_only_a_market_close_of_a_named_position_is_left_out(self) -> None:
        """A resting order that names a position can fill after the position
        closed some other way: it counts like any order."""
        assert WorkingOrder.of_entry(_entry(OrderType.MARKET, position_ticket=7)) is None
        assert WorkingOrder.of_entry(_entry(OrderType.CLOSE_BY, position_ticket=7)) is None
        assert WorkingOrder.of_entry(_entry(OrderType.STOP, position_ticket=7)) == WorkingOrder(
            symbol="WINZ26", side=BUY, volume=Decimal(2)
        )
        assert WorkingOrder.of_entry(_entry(OrderType.LIMIT)) is not None

    def test_the_terminal_and_the_journal_count_each_order_once(self) -> None:
        journaled = (
            _entry(OrderType.LIMIT, ticket=10),  # rests at the terminal, partly filled
            _entry(OrderType.LIMIT, ticket=None, client_order_id="co-2"),  # in flight
        )
        resting = (
            _order(ticket=10, volume_current=1),
            _order(ticket=11, volume_current=3),  # placed outside the bridge
        )

        counted = working_orders(journaled, resting)

        assert sorted(order.volume for order in counted) == [
            Decimal(1),
            Decimal(2),
            Decimal(3),
        ]

    def test_an_order_placed_outside_the_bridge_counts(self) -> None:
        outside = working_orders((), (_order(ticket=11, volume_current=2),))

        assert fault(BUY, 1, orders=outside) is not None


class TestParsing:
    def test_a_root_and_its_limit(self) -> None:
        limits = parse_position_limits('{"WIN": {"max_position": 2}, "WDO": {"max_position": 1}}')

        assert limits.roots == {
            "WIN": RootLimit(max_position=Decimal(2)),
            "WDO": RootLimit(max_position=Decimal(1)),
        }

    @pytest.mark.parametrize(
        "raw",
        [
            "[]",
            "not json",
            '{"WIN": 2}',
            '{"WIN": {}}',
            '{"WIN": {"max_position": 0}}',
            '{"WIN": {"max_position": -1}}',
            '{"WIN": {"max_position": "2"}}',
            '{"WIN": {"max_position": true}}',
            '{"WIN": {"max_position": 2, "max_lots": 1}}',
            '{"win": {"max_position": 2}}',
            '{"": {"max_position": 2}}',
            '{"WIN": {"max_position": 2}, "WIN": {"max_position": 1}}',
            '{"WIN": {"max_position": 2}, "WINZ26": {"max_position": 5}}',
        ],
    )
    def test_anything_malformed_is_refused(self, raw: str) -> None:
        with pytest.raises(ValueError, match="MT5_BRIDGE_POSITION_LIMITS"):
            parse_position_limits(raw)


def _entry(
    order_type: OrderType,
    *,
    position_ticket: int | None = None,
    ticket: int | None = None,
    client_order_id: str = "co-1",
) -> JournalEntry:
    now = datetime(2026, 12, 10, tzinfo=UTC)
    return JournalEntry(
        client_order_id=client_order_id,
        payload_hash="h",
        symbol="WINZ26",
        side=BUY,
        order_type=order_type,
        volume=Decimal(2),
        price=Decimal(100),
        notional_price=None,
        time_in_force=TimeInForce.DAY,
        magic=0,
        state=BridgeOrderState.ACKNOWLEDGED,
        ticket=ticket,
        mt5_retcode=None,
        mt5_last_error=None,
        reason=None,
        operation_id=None,
        replaces_client_order_id=None,
        replaced_by_client_order_id=None,
        created_at=now,
        updated_at=now,
        position_ticket=position_ticket,
    )


def _order(*, ticket: int, volume_current: int) -> Mt5Order:
    return Mt5Order(
        ticket=ticket,
        symbol="WINZ26",
        side=BUY,
        order_type=OrderType.LIMIT,
        state=Mt5OrderState.PLACED,
        volume_initial=Decimal(2),
        volume_current=Decimal(volume_current),
        price_open=Decimal(90),
        stop_loss=None,
        take_profit=None,
        time_setup=0,
        time_expiration=None,
        magic=0,
        comment="",
        time_in_force=TimeInForce.DAY,
        filling_mode=FillingMode.RETURN,
    )


class TestOrderSizeAndTurnover:
    LIMITS = parse_position_limits(
        '{"WIN": {"max_position": 4, "max_order": 2, "max_traded_per_day": 6},'
        ' "WDO": {"max_position": 1}}'
    )

    def test_the_optional_caps_are_read(self) -> None:
        win, wdo = self.LIMITS.roots["WIN"], self.LIMITS.roots["WDO"]

        assert (win.max_order, win.max_traded_per_day) == (Decimal(2), Decimal(6))
        assert (wdo.max_order, wdo.max_traded_per_day) == (None, None)

    @pytest.mark.parametrize(
        "raw",
        [
            '{"WIN": {"max_order": 1}}',
            '{"WIN": {"max_position": 2, "max_order": 0}}',
            '{"WIN": {"max_position": 2, "max_traded_per_day": true}}',
            '{"WIN": {"max_position": 2, "max_traded_per_day": 1.5}}',
        ],
    )
    def test_a_malformed_cap_is_refused(self, raw: str) -> None:
        with pytest.raises(ValueError, match="MT5_BRIDGE_POSITION_LIMITS"):
            parse_position_limits(raw)

    def test_order_size(self) -> None:
        assert order_size_fault(self.LIMITS, symbol="WINZ26", volume=Decimal(2)) is None
        assert order_size_fault(self.LIMITS, symbol="WINZ26", volume=Decimal(3)) == (
            "order size of WIN: 3 exceeds max_order 2"
        )
        assert order_size_fault(self.LIMITS, symbol="WDOF27", volume=Decimal(9)) is None

    def test_turnover_counts_the_root_s_deals_on_both_sides_and_its_working_orders(
        self,
    ) -> None:
        deals = [
            deal("WINZ26", OrderSide.BUY, "2"),
            deal("WING27", OrderSide.SELL, "1"),
            deal("WDOF27", OrderSide.BUY, "9"),
        ]
        working = [
            WorkingOrder(symbol="WINZ26", side=OrderSide.SELL, volume=Decimal(1)),
            WorkingOrder(symbol="WDOF27", side=OrderSide.SELL, volume=Decimal(5)),
        ]

        # 3 traded + 1 working + 2 new = 6: at the cap.
        assert (
            traded_today_fault(
                self.LIMITS,
                symbol="WINZ26",
                volume=Decimal(2),
                deals_today=deals,
                working=working,
            )
            is None
        )
        assert traded_today_fault(
            self.LIMITS,
            symbol="WINZ26",
            volume=Decimal(3),
            deals_today=deals,
            working=working,
        ) == (
            "traded per day of WIN: 3 traded and 1 working, 7 with this order, "
            "exceeds max_traded_per_day 6"
        )
        assert not self.LIMITS.caps_traded_per_day("WDOF27")


def deal(symbol: str, side: OrderSide, volume: str) -> Mt5Deal:
    return Mt5Deal(
        ticket=1,
        order_ticket=1,
        symbol=symbol,
        side=side,
        entry=DealEntry.IN,
        volume=Decimal(volume),
        price=Decimal(100),
        commission=Decimal(0),
        swap=Decimal(0),
        profit=Decimal(0),
        time_msc=0,
        magic=0,
        comment="",
    )


def test_the_trading_day_starts_at_midnight_in_sao_paulo() -> None:
    policy = TradingDayPolicy("America/Sao_Paulo")
    late_evening = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)  # 23:00 on the 9th, local

    assert policy.day_start(late_evening) == datetime(2026, 12, 9, 3, 0, tzinfo=UTC)


class TestTradingWindow:
    WINDOW = '{"WIN": {"max_position": 2, "window": "09:05-17:45"}}'

    def test_a_window_is_read_as_local_times(self) -> None:
        window = parse_position_limits(self.WINDOW).roots["WIN"].window

        assert str(window) == "09:05-17:45"

    @pytest.mark.parametrize(
        "value",
        ['"9:05-17:45"', '"09:05"', '"17:45-09:05"', '"10:00-10:00"', "905", '"24:00-25:00"'],
    )
    def test_a_malformed_window_is_refused(self, value: str) -> None:
        with pytest.raises(ValueError, match="WIN.window"):
            parse_position_limits('{"WIN": {"max_position": 2, "window": ' + value + "}}")

    @pytest.mark.parametrize(
        ("local", "inside"),
        [
            ("2026-12-09T09:05:00", True),  # a Wednesday, at the start
            ("2026-12-09T17:44:59", True),
            ("2026-12-09T17:45:00", False),  # the end is excluded
            ("2026-12-09T09:04:59", False),
            ("2026-12-12T10:00:00", False),  # a Saturday
            ("2026-12-13T10:00:00", False),  # a Sunday
        ],
    )
    def test_the_window_holds_monday_to_friday(self, local: str, inside: bool) -> None:
        limits = parse_position_limits(self.WINDOW)
        zone = TradingDayPolicy("America/Sao_Paulo")
        instant = zone.localize(datetime.fromisoformat(local + "-03:00"))

        fault = window_fault(limits, symbol="WINZ26", local=instant)

        assert (fault is None) is inside

    def test_the_fault_names_the_root_and_the_local_time(self) -> None:
        limits = parse_position_limits(self.WINDOW)
        local = TradingDayPolicy("America/Sao_Paulo").localize(
            datetime(2026, 12, 9, 21, 30, tzinfo=UTC)
        )

        assert window_fault(limits, symbol="WINZ26", local=local) == (
            "outside the trading window of WIN: 09:05-17:45 Monday to Friday, it is Wed 18:30 -03"
        )

    def test_a_root_without_a_window_and_an_uncapped_symbol_pass(self) -> None:
        limits = parse_position_limits('{"WIN": {"max_position": 2}}')
        saturday = datetime(2026, 12, 12, 13, 0, tzinfo=UTC)

        assert window_fault(limits, symbol="WINZ26", local=saturday) is None
        assert window_fault(limits, symbol="PETR4", local=saturday) is None
