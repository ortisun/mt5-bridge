"""Field combinations an order request must respect before it is journaled.

A value that has no meaning for the order's type is refused rather than
silently ignored, so a client never believes the terminal honoured it:
``stop_limit_price`` belongs to a STOP_LIMIT order only (and a STOP_LIMIT
order needs one), ``deviation`` to a MARKET order only, and a GTD_DAY order
needs the ``expiration`` whose day it lasts until.

The checks are shared by REST and gRPC; each reports a fault its own way
(a JSON Pointer into the body, a message field), from the field name here.
Combinations that existed before these fields keep their old behaviour: a
LIMIT order without a price, for instance, is still journaled and rejected
by the terminal's own check.
"""

from dataclasses import dataclass
from decimal import Decimal

from mt5_bridge.mt5.models import OrderType, TimeInForce


@dataclass(frozen=True, slots=True)
class ShapeFault:
    field: str
    detail: str


class InvalidOrderShape(ValueError):
    """Raised before anything is journaled: nothing changed, so the client
    corrects the request and sends it again under the same id."""

    def __init__(self, faults: tuple[ShapeFault, ...]) -> None:
        super().__init__("; ".join(f"{fault.field} {fault.detail}" for fault in faults))
        self.faults = faults


def order_shape_faults(
    *,
    order_type: OrderType,
    time_in_force: TimeInForce,
    expiration: int | None,
    stop_limit_price: Decimal | None,
    deviation: int | None,
) -> tuple[ShapeFault, ...]:
    faults: list[ShapeFault] = []
    if order_type is OrderType.CLOSE_BY:
        faults.append(
            ShapeFault("type", "CLOSE_BY is sent through POST /v1/positions/{ticket}/close-by")
        )
    if order_type is OrderType.STOP_LIMIT and stop_limit_price is None:
        faults.append(ShapeFault("stop_limit_price", "is required for a STOP_LIMIT order"))
    if order_type is not OrderType.STOP_LIMIT and stop_limit_price is not None:
        faults.append(ShapeFault("stop_limit_price", "is allowed only on a STOP_LIMIT order"))
    if stop_limit_price is not None and stop_limit_price <= 0:
        faults.append(ShapeFault("stop_limit_price", "must be greater than zero"))
    if deviation is not None and order_type is not OrderType.MARKET:
        faults.append(ShapeFault("deviation", "is allowed only on a MARKET order"))
    if deviation is not None and deviation < 0:
        faults.append(ShapeFault("deviation", "must not be negative"))
    if time_in_force is TimeInForce.GTD_DAY and expiration is None:
        faults.append(ShapeFault("expiration", "is required for time_in_force GTD_DAY"))
    return tuple(faults)


def amend_shape_faults(*, stop_limit_price: Decimal | None) -> tuple[ShapeFault, ...]:
    """Whether the order is a STOP_LIMIT is known only from its journal
    entry, so ``OrderService.amend_order`` checks that part itself."""
    if stop_limit_price is not None and stop_limit_price <= 0:
        return (ShapeFault("stop_limit_price", "must be greater than zero"),)
    return ()


__all__ = ["InvalidOrderShape", "ShapeFault", "amend_shape_faults", "order_shape_faults"]
