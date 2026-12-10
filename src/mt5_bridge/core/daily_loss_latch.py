"""The daily-loss latch and the day rollover of its baseline (plan §107).

``LimitsGuard`` refuses a new order while the day's loss is at or above
``max_daily_loss``, but on its own that is a threshold: it opens again as soon
as equity recovers. The latch makes it a decision. When an equity reading
shows the loss at the limit, the kill switch is escalated to
``HALTED``, which is persisted, survives a restart and does not move with
equity. Orders that only lower exposure still pass (a market close of a named
position, a close-by, FLATTEN). Only an operator's rearm returns to
``NORMAL``; a rearm while the loss is still at the limit latches again at the
next reading.

The baseline the loss is measured from belongs to a trading day
(``TradingDayPolicy``). When a reading falls on a new day, the running
process stores the new day's baseline (``DailyLossBaseline``), the current
equity, and measures from it; before this, only a restart did. The day only
moves forward, and only while the clock is trusted: a clock stepped back
across midnight, or one far off true time, would otherwise store a baseline
in the middle of a day and forgive the loss already taken.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from mt5_bridge.core.daily_loss_baseline import DailyLossBaseline, TradingDayPolicy
from mt5_bridge.core.kill_switch import KillSwitch, KillSwitchAction, KillSwitchState
from mt5_bridge.core.limits_state_provider import AccountEquityTracker


@dataclass(frozen=True, slots=True)
class LatchObservation:
    rolled_to: str | None
    """The new trading day, when this reading started one."""
    latched: bool
    """This reading escalated the kill switch."""
    daily_loss: Decimal


@dataclass(frozen=True, slots=True)
class DailyLossLatch:
    baselines: DailyLossBaseline
    trading_day_policy: TradingDayPolicy
    kill_switch: KillSwitch
    max_daily_loss: Decimal
    new_account_allowed: bool = False
    """As at boot: true when accounts come from the operator's catalogue."""

    def observe(
        self,
        tracker: AccountEquityTracker,
        *,
        account_id: str,
        equity: Decimal,
        now: datetime,
        clock_trusted: bool = True,
    ) -> LatchObservation:
        """Record one equity reading of the bound account: roll the baseline
        over when a later trading day started and ``clock_trusted`` (the
        measured drift is within its threshold), then latch when the loss
        reached the limit. A tracker whose evidence is unavailable never
        latches, and a rollover leaves it unavailable: ``LimitsGuard``
        already refuses every new order on it, until a restart."""
        today = self.trading_day_policy.trading_day(now)
        known_day = tracker.trading_day
        rolled_to: str | None = None
        # ISO dates compare in calendar order.
        if clock_trusted and (known_day is None or today > known_day):
            baseline = self.baselines.resolve(
                account_id=account_id,
                trading_day_policy=self.trading_day_policy,
                now=now,
                current_equity=equity,
                new_account_allowed=self.new_account_allowed,
            )
            unavailable = tracker.evidence_unavailable_reason or (
                baseline.reason if baseline.stale else None
            )
            tracker.rebind(
                baseline_equity=None if baseline.stale else baseline.baseline_equity,
                current_equity=equity,
                now=now,
                unavailable_reason=unavailable,
                trading_day=today,
            )
            rolled_to = today if known_day is not None else None
        else:
            tracker.record(equity, now=now)

        loss = tracker.daily_loss()
        latched = False
        if tracker.evidence_unavailable_reason is None and loss >= self.max_daily_loss:
            before = self.kill_switch.status().state
            after = self.kill_switch.activate(
                KillSwitchAction.HALT_NEW_ORDERS,
                reason=(
                    f"daily loss {loss} reached max_daily_loss {self.max_daily_loss} "
                    f"on trading day {today}"
                ),
                now=now,
            ).state
            latched = before is KillSwitchState.NORMAL and after is not KillSwitchState.NORMAL
        return LatchObservation(rolled_to=rolled_to, latched=latched, daily_loss=loss)
