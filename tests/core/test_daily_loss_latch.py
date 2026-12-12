"""The daily-loss latch (plan §107): a loss at the limit halts new orders and
stays halted when equity recovers, across a restart and across the day's end;
only a rearm reopens, and a rearm still at the limit latches again."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from mt5_bridge.core.daily_loss_baseline import DailyLossBaseline, TradingDayPolicy
from mt5_bridge.core.daily_loss_latch import DailyLossLatch
from mt5_bridge.core.database import BridgeDatabase
from mt5_bridge.core.kill_switch import KillSwitch, KillSwitchAction, KillSwitchState
from mt5_bridge.core.limits_state_provider import AccountEquityTracker
from mt5_bridge.core.metrics_port import NullMetrics

SAO_PAULO = TradingDayPolicy("America/Sao_Paulo")
DAY_1_OPEN = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)  # 09:00 in Sao Paulo
DAY_1_CLOSE = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
DAY_1_LATE = datetime(2026, 12, 11, 2, 59, tzinfo=UTC)  # 23:59 in Sao Paulo, still day 1
DAY_2_OPEN = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
ACCOUNT = "12345678"
LIMIT = Decimal(1000)
START = Decimal(100_000)


class Desk:
    """One account's database, kill switch, tracker and latch, booted at the
    day's open as ``main.boot`` does."""

    def __init__(self, path: Path, *, at: datetime = DAY_1_OPEN, equity: Decimal = START) -> None:
        self.db = BridgeDatabase(str(path))
        self.kill_switch = KillSwitch(self.db, now=at, metrics=NullMetrics())
        baselines = DailyLossBaseline(self.db)
        baseline = baselines.resolve(
            account_id=ACCOUNT, trading_day_policy=SAO_PAULO, now=at, current_equity=equity
        )
        self.tracker = AccountEquityTracker()
        self.tracker.record(baseline.baseline_equity, now=at)
        self.tracker.record(equity, now=at)
        self.tracker.trading_day = SAO_PAULO.trading_day(at)
        self.latch = DailyLossLatch(
            baselines=baselines,
            trading_day_policy=SAO_PAULO,
            kill_switch=self.kill_switch,
            max_daily_loss=LIMIT,
        )

    def read(self, equity: int | Decimal, at: datetime) -> bool:
        return self.latch.observe(
            self.tracker, account_id=ACCOUNT, equity=Decimal(equity), now=at
        ).latched

    @property
    def state(self) -> KillSwitchState:
        return self.kill_switch.status().state


def test_a_loss_below_the_limit_does_not_latch(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db")

    assert desk.read(START - 999, DAY_1_CLOSE) is False
    assert desk.state is KillSwitchState.NORMAL


def test_a_loss_at_the_limit_halts_new_orders_with_its_reason(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db")

    assert desk.read(START - 1000, DAY_1_CLOSE) is True
    status = desk.kill_switch.status()
    assert status.state is KillSwitchState.HALTED
    assert status.reason == "daily loss 1000 reached max_daily_loss 1000 on trading day 2026-12-10"


def test_the_latch_holds_when_equity_recovers(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db")
    desk.read(START - 1500, DAY_1_CLOSE)

    desk.read(START + 500, DAY_1_LATE)

    assert desk.state is KillSwitchState.HALTED


def test_a_restart_keeps_the_latch_and_the_days_baseline(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db")
    desk.read(START - 1500, DAY_1_CLOSE)
    desk.db.close()

    restarted = Desk(tmp_path / "b.db", at=DAY_1_LATE, equity=START - 400)

    assert restarted.state is KillSwitchState.HALTED
    assert restarted.tracker.daily_loss() == Decimal(400)


def test_the_baseline_rolls_over_at_the_days_end_without_a_restart(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db")
    desk.read(START - 900, DAY_1_LATE)

    seen = desk.latch.observe(desk.tracker, account_id=ACCOUNT, equity=START - 900, now=DAY_2_OPEN)

    assert seen.rolled_to == "2026-12-11"
    assert desk.tracker.daily_loss() == Decimal(0)
    # Day two's loss counts from day two's opening equity, and is stored.
    assert desk.read(START - 900 - 1000, DAY_2_OPEN) is True
    stored = DailyLossBaseline(desk.db).resolve(
        account_id=ACCOUNT, trading_day_policy=SAO_PAULO, now=DAY_2_OPEN, current_equity=START
    )
    assert stored.baseline_equity == START - 900


def test_the_days_end_does_not_rearm_a_latch(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db")
    desk.read(START - 1500, DAY_1_CLOSE)

    desk.read(START - 1500, DAY_2_OPEN)

    assert desk.state is KillSwitchState.HALTED


def test_a_rearm_still_at_the_limit_latches_again(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db")
    desk.read(START - 1500, DAY_1_CLOSE)
    desk.kill_switch.rearm(now=DAY_1_CLOSE)

    assert desk.read(START - 1200, DAY_1_LATE) is True
    assert desk.state is KillSwitchState.HALTED


def test_a_rearm_after_the_day_rolled_over_stays_open(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db")
    desk.read(START - 1500, DAY_1_CLOSE)
    desk.read(START - 1500, DAY_2_OPEN)
    desk.kill_switch.rearm(now=DAY_2_OPEN)

    assert desk.read(START - 1600, DAY_2_OPEN) is False
    assert desk.state is KillSwitchState.NORMAL


def test_a_higher_state_is_kept(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db")
    desk.kill_switch.activate(KillSwitchAction.FLATTEN, reason="operator", now=DAY_1_OPEN)

    assert desk.read(START - 1500, DAY_1_CLOSE) is False
    assert desk.state is KillSwitchState.FLATTENED
    assert desk.kill_switch.status().reason == "operator"


def test_unavailable_evidence_never_latches(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db")
    desk.tracker.mark_unavailable("baseline belongs to another account")

    assert desk.read(START - 5000, DAY_1_CLOSE) is False
    assert desk.state is KillSwitchState.NORMAL


DAY_2_JUST_AFTER_MIDNIGHT = datetime(2026, 12, 11, 3, 1, tzinfo=UTC)  # 00:01 in Sao Paulo
DAY_2_CLOSE = datetime(2026, 12, 11, 20, 0, tzinfo=UTC)


def test_a_clock_stepped_back_across_midnight_forgives_nothing(tmp_path: Path) -> None:
    """Review finding: a reading dated the day before must not store an
    earlier day's baseline over today's."""
    desk = Desk(tmp_path / "b.db", at=DAY_2_JUST_AFTER_MIDNIGHT)
    desk.read(START - 500, DAY_2_JUST_AFTER_MIDNIGHT)

    desk.read(START - 500, DAY_1_LATE)  # the clock steps back two minutes
    desk.read(START - 1400, DAY_2_CLOSE)

    assert desk.tracker.daily_loss() == Decimal(1400)
    assert desk.state is KillSwitchState.HALTED


def test_the_stored_baseline_of_a_later_day_is_never_replaced(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db", at=DAY_2_OPEN)

    earlier = DailyLossBaseline(desk.db).resolve(
        account_id=ACCOUNT, trading_day_policy=SAO_PAULO, now=DAY_1_CLOSE, current_equity=Decimal(1)
    )

    assert earlier.baseline_equity == START


def test_no_rollover_while_the_clock_is_not_trusted(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db")
    desk.read(START - 900, DAY_1_CLOSE)

    seen = desk.latch.observe(
        desk.tracker,
        account_id=ACCOUNT,
        equity=START - 900,
        now=DAY_2_OPEN,
        clock_trusted=False,
    )

    assert seen.rolled_to is None
    assert desk.tracker.daily_loss() == Decimal(900)
    assert desk.read(START - 900, DAY_2_OPEN) is False  # trusted again: rolls over
    assert desk.tracker.daily_loss() == Decimal(0)


def test_unavailable_evidence_stays_unavailable_across_the_rollover(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db")
    desk.tracker.mark_unavailable("baseline belongs to another account")

    desk.read(START, DAY_2_OPEN)

    assert desk.tracker.evidence_unavailable_reason == "baseline belongs to another account"


def test_a_tracker_without_a_day_takes_the_stored_baseline(tmp_path: Path) -> None:
    desk = Desk(tmp_path / "b.db")
    desk.read(START - 300, DAY_1_CLOSE)
    fresh = AccountEquityTracker()

    desk.latch.observe(fresh, account_id=ACCOUNT, equity=START - 300, now=DAY_1_LATE)

    assert (fresh.trading_day, fresh.daily_loss()) == ("2026-12-10", Decimal(300))
