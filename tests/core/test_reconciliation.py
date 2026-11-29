"""Boot reconciliation: a crash between send and journal write resolves to
either the real terminal state (unique match) or UNKNOWN (never a guess).
"""

import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from mt5_bridge.core.database import BridgeDatabase
from mt5_bridge.core.oms_state import BridgeOrderState
from mt5_bridge.core.order_journal import JournalEntry, OrderJournal
from mt5_bridge.core.reconciliation import classify_close_by, derive_tag, reconcile_on_boot
from mt5_bridge.core.sequence_log import SequenceLog
from mt5_bridge.mt5.fake_client import FakeMt5Client
from mt5_bridge.mt5.models import (
    DealEntry,
    FillingMode,
    Mt5Credentials,
    Mt5Deal,
    Mt5Position,
    NewOrderIntent,
    OrderSide,
    OrderType,
    PositionAccounting,
    TimeInForce,
)

from testkit.clock import FixedClock
from testkit.fixtures import WINZ25, default_account, default_symbols

NOW_MS = 1_700_000_000_000
NOW = datetime.fromtimestamp(NOW_MS / 1000, tz=UTC)
WINDOW = timedelta(hours=1)
MAGIC = 777


def make_pieces() -> tuple[OrderJournal, SequenceLog, BridgeDatabase, FakeMt5Client, FixedClock]:
    db = BridgeDatabase(":memory:")
    journal = OrderJournal(db)
    sequence_log = SequenceLog(db)
    clock = FixedClock(NOW_MS)
    client = FakeMt5Client(symbols=default_symbols(), account=default_account(), clock=clock)
    client.connect(Mt5Credentials(login=1, password="x", server="Demo"))
    return journal, sequence_log, db, client, clock


def leave_stuck_in_received(
    journal: OrderJournal, db: BridgeDatabase, client_order_id: str
) -> None:
    """Simulate the crash: RECEIVED was committed, nothing else ever ran."""
    with db.transaction() as conn:
        journal.begin_receive(
            conn,
            client_order_id=client_order_id,
            payload_hash="hash",
            symbol=WINZ25,
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            volume=Decimal(1),
            price=Decimal(100),
            time_in_force=TimeInForce.DAY,
            magic=MAGIC,
            now=NOW,
        )


def send_directly_to_broker(client: FakeMt5Client, *, comment: str) -> int:
    """Simulate the order having actually reached the broker."""
    result = client.order_send(
        NewOrderIntent(
            symbol=WINZ25,
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            price=Decimal(100),
            volume=Decimal(1),
            time_in_force=TimeInForce.DAY,
            filling_mode=FillingMode.RETURN,
            magic=MAGIC,
            comment=comment,
        )
    )
    assert result.order is not None
    return result.order


class TestNoOp:
    def test_no_unconfirmed_entries_is_a_no_op(self) -> None:
        journal, sequence_log, db, client, clock = make_pieces()

        report = reconcile_on_boot(
            journal=journal,
            sequence_log=sequence_log,
            db=db,
            client=client,
            clock=clock,
            window=WINDOW,
        )

        assert report.resolved == ()
        assert report.unknown == ()


class TestUniqueMatchResolves:
    def test_a_uniquely_tagged_broker_order_resolves_the_crashed_entry(self) -> None:
        journal, sequence_log, db, client, clock = make_pieces()
        client_order_id = "co-crash-1"
        tag = derive_tag(client_order_id)
        leave_stuck_in_received(journal, db, client_order_id)
        send_directly_to_broker(client, comment=tag)

        report = reconcile_on_boot(
            journal=journal,
            sequence_log=sequence_log,
            db=db,
            client=client,
            clock=clock,
            window=WINDOW,
        )

        assert report.resolved == (client_order_id,)
        assert report.unknown == ()
        entry = journal.get_no_transaction(client_order_id)
        assert entry is not None
        assert entry.state is BridgeOrderState.ACKNOWLEDGED
        assert entry.ticket is not None

    def test_resolution_appends_an_executions_sequence_log_event(self) -> None:
        journal, sequence_log, db, client, clock = make_pieces()
        client_order_id = "co-crash-2"
        tag = derive_tag(client_order_id)
        leave_stuck_in_received(journal, db, client_order_id)
        send_directly_to_broker(client, comment=tag)

        reconcile_on_boot(
            journal=journal,
            sequence_log=sequence_log,
            db=db,
            client=client,
            clock=clock,
            window=WINDOW,
        )

        result = sequence_log.read_from_no_transaction(stream="executions", from_seq=1)
        assert len(result.events) == 1
        assert client_order_id in result.events[0].payload_json


class TestUnresolvedStaysUnknown:
    def test_no_matching_broker_order_leaves_it_unknown(self) -> None:
        journal, sequence_log, db, client, clock = make_pieces()
        client_order_id = "co-lost"
        leave_stuck_in_received(journal, db, client_order_id)
        # Nothing sent to the broker at all: the send never went out, or the
        # bridge crashed even before that.

        report = reconcile_on_boot(
            journal=journal,
            sequence_log=sequence_log,
            db=db,
            client=client,
            clock=clock,
            window=WINDOW,
        )

        assert report.resolved == ()
        assert report.unknown == (client_order_id,)
        entry = journal.get_no_transaction(client_order_id)
        assert entry is not None
        assert entry.state is BridgeOrderState.UNKNOWN

    def test_an_ambiguous_multi_candidate_match_leaves_it_unknown(self) -> None:
        journal, sequence_log, db, client, clock = make_pieces()
        client_order_id = "co-ambiguous"
        tag = derive_tag(client_order_id)
        leave_stuck_in_received(journal, db, client_order_id)
        send_directly_to_broker(client, comment=tag)
        send_directly_to_broker(client, comment=tag)  # two candidates, same tag+magic

        report = reconcile_on_boot(
            journal=journal,
            sequence_log=sequence_log,
            db=db,
            client=client,
            clock=clock,
            window=WINDOW,
        )

        assert report.unknown == (client_order_id,)
        entry = journal.get_no_transaction(client_order_id)
        assert entry is not None
        assert entry.state is BridgeOrderState.UNKNOWN


LONG, SHORT = 11, 12


def close_by_entry(
    journal: OrderJournal, db: BridgeDatabase, pair: tuple[int, int] = (LONG, SHORT)
) -> JournalEntry:
    with db.transaction() as conn:
        _outcome, entry = journal.begin_receive(
            conn,
            client_order_id="cb-1",
            payload_hash="hash",
            symbol=WINZ25,
            side=OrderSide.SELL,
            order_type=OrderType.CLOSE_BY,
            volume=Decimal(1),
            price=None,
            time_in_force=TimeInForce.DAY,
            magic=MAGIC,
            now=NOW,
            position_ticket=pair[0],
            position_by_ticket=pair[1],
        )
    return entry


def out_by(position_ticket: int, *, order_ticket: int = 50) -> Mt5Deal:
    return Mt5Deal(
        ticket=position_ticket + 100,
        order_ticket=order_ticket,
        symbol=WINZ25,
        side=OrderSide.SELL,
        entry=DealEntry.OUT_BY,
        volume=Decimal(1),
        price=Decimal(100),
        commission=Decimal(0),
        swap=Decimal(0),
        profit=Decimal(0),
        time_msc=NOW_MS,
        magic=0,
        comment="",
        position_ticket=position_ticket,
    )


def position(ticket: int) -> Mt5Position:
    return Mt5Position(
        ticket=ticket,
        symbol=WINZ25,
        side=OrderSide.BUY if ticket == LONG else OrderSide.SELL,
        volume=Decimal(1),
        price_open=Decimal(100),
        price_current=Decimal(100),
        swap=Decimal(0),
        profit=Decimal(0),
        time_open=0,
        magic=MAGIC,
        comment="",
    )


class TestCloseBy:
    """Close-by orders are not in the terminal's order lists; the deals and
    the positions decide."""

    def test_one_order_closing_both_positions_is_filled(self) -> None:
        journal, _log, db, _client, _clock = make_pieces()
        entry = close_by_entry(journal, db)

        assert classify_close_by(entry, deals=[out_by(LONG), out_by(SHORT)], positions=[]) == (
            BridgeOrderState.FILLED,
            50,
            "reconciled from the close-by deals",
        )

    def test_both_positions_open_and_no_deal_is_rejected(self) -> None:
        journal, _log, db, _client, _clock = make_pieces()
        entry = close_by_entry(journal, db)

        state, ticket, _reason = classify_close_by(
            entry, deals=[], positions=[position(LONG), position(SHORT)]
        )

        assert (state, ticket) == (BridgeOrderState.REJECTED, None)

    def test_a_single_deal_a_gone_position_or_unread_positions_stay_unknown(self) -> None:
        journal, _log, db, _client, _clock = make_pieces()
        entry = close_by_entry(journal, db)

        cases: list[tuple[list[Mt5Deal], list[Mt5Position] | None]] = [
            ([out_by(LONG)], []),
            ([out_by(LONG, order_ticket=50), out_by(SHORT, order_ticket=51)], []),
            ([], [position(LONG)]),
            ([], None),
        ]
        for deals, positions in cases:
            state, _ticket, _reason = classify_close_by(entry, deals=deals, positions=positions)
            assert state is BridgeOrderState.UNKNOWN, (deals, positions)

    def test_boot_reconciliation_rejects_a_crashed_close_by_whose_positions_are_open(
        self,
    ) -> None:
        journal, sequence_log, db, _client, clock = make_pieces()
        client = FakeMt5Client(
            symbols=default_symbols(),
            account=dataclasses.replace(
                default_account(), position_accounting=PositionAccounting.HEDGING
            ),
            clock=clock,
        )
        client.connect(Mt5Credentials(login=1, password="x", server="Demo"))
        client.set_tick(
            WINZ25, bid=Decimal(100), ask=Decimal(105), last=Decimal(100), volume=Decimal(1)
        )
        for side in (OrderSide.BUY, OrderSide.SELL):
            client.order_send(
                NewOrderIntent(
                    symbol=WINZ25,
                    side=side,
                    order_type=OrderType.MARKET,
                    volume=Decimal(1),
                    time_in_force=TimeInForce.DAY,
                    filling_mode=FillingMode.RETURN,
                    magic=MAGIC,
                    comment="open",
                )
            )
        long, short = (p.ticket for p in client.positions())
        close_by_entry(journal, db, (long, short))

        report = reconcile_on_boot(
            journal=journal,
            sequence_log=sequence_log,
            db=db,
            client=client,
            clock=clock,
            window=WINDOW,
        )

        assert report.resolved == ("cb-1",)
        entry = journal.get_no_transaction("cb-1")
        assert entry is not None
        assert entry.state is BridgeOrderState.REJECTED
        assert entry.reason is not None
        assert entry.reason.endswith("at boot reconciliation")
