"""What activating the kill switch did beyond its state (plan §107).

Activating the switch only changes its stored state; the cancellation and
the closing orders are a separate step, so both are visible on their own in
the audit trail. Shared by the REST and gRPC routes.
"""

from dataclasses import dataclass

from mt5_bridge.core.kill_switch import KillSwitchAction
from mt5_bridge.core.order_journal import JournalEntry
from mt5_bridge.core.order_service import OrderService


@dataclass(frozen=True, slots=True)
class KillSwitchEffects:
    canceled: tuple[int, ...]
    """Tickets of the working orders the terminal canceled."""
    cancel_failed: tuple[int, ...]
    """Tickets the terminal did not cancel."""
    closing_orders: tuple[JournalEntry, ...]
    """FLATTEN's closing orders, one per position, as journaled."""
    flat: bool | None
    """FLATTEN only: no position open afterwards; ``None`` when the terminal
    could not tell, and for the other actions."""


NO_EFFECTS = KillSwitchEffects(canceled=(), cancel_failed=(), closing_orders=(), flat=None)


async def apply_kill_switch_action(
    orders: OrderService, action: KillSwitchAction
) -> KillSwitchEffects:
    if action is KillSwitchAction.CANCEL_ALL:
        report = await orders.cancel_all()
        return KillSwitchEffects(
            canceled=report.canceled,
            cancel_failed=report.failed,
            closing_orders=(),
            flat=None,
        )
    if action is KillSwitchAction.FLATTEN:
        result = await orders.flatten()
        return KillSwitchEffects(
            canceled=result.cancel.canceled,
            cancel_failed=result.cancel.failed,
            closing_orders=tuple(submitted.entry for submitted in result.submitted),
            flat=result.flat,
        )
    return NO_EFFECTS
