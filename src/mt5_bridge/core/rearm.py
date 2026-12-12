"""Rearming the kill switch (plan §107): the operator's act, with a reason,
and never over an order whose outcome is not known.

An UNKNOWN order may have filled or may still be working; rearming over it
lets new orders count exposure that is not there, or miss exposure that is.
Reconcile it first (``POST /v1/orders/{id}/reconcile``).
"""

from datetime import datetime

from mt5_bridge.core.kill_switch import KillSwitch, KillSwitchStatus
from mt5_bridge.core.order_journal import OrderJournal

REASON_MAX_LENGTH = 500


class RearmRefused(Exception):
    """The kill switch stays as it is; ``detail`` says why."""


def rearm(
    kill_switch: KillSwitch, journal: OrderJournal, *, reason: str, now: datetime
) -> KillSwitchStatus:
    """``reason`` must already be a non-blank text of at most
    ``REASON_MAX_LENGTH`` characters (the API validates it)."""
    unknown = journal.unknown_ids_no_transaction()
    if unknown:
        listed = ", ".join(unknown[:5]) + (", ..." if len(unknown) > 5 else "")
        raise RearmRefused(
            f"{len(unknown)} UNKNOWN order(s) must be reconciled before a rearm: {listed}"
        )
    return kill_switch.rearm(now=now, reason=f"rearmed: {reason.strip()}")
