"""Narrowing the terminal's order and deal history, for REST and gRPC alike."""

from mt5_bridge.mt5.models import Mt5Deal, Mt5Order


def history_filter[R: (Mt5Order, Mt5Deal)](
    records: tuple[R, ...], *, symbol: str | None, position_ticket: int | None
) -> list[R]:
    """The terminal's history narrowed to one symbol and/or one position. The
    terminal is asked for the whole date range and the bridge filters: its
    own position filter ignores the dates, and its group filter is a pattern
    a symbol name is not guaranteed to match literally."""
    return [
        record
        for record in records
        if (symbol is None or record.symbol == symbol)
        and (position_ticket is None or record.position_ticket == position_ticket)
    ]
