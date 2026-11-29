# Using the MT5 bridge as an agent

The bridge is a gateway to one MetaTrader 5 terminal logged in to one broker
account at a time. These tools call its REST API. The bridge has no strategy:
it reads the terminal and sends the orders it is told to send.

The operator chooses which tools you are offered. If a tool this guide names
is missing, you were not given it: say so instead of looking for another way
to do the same thing.

## Reading

- Start with `get_health`. If the terminal is not connected, market data and
  orders will fail; say so instead of retrying.
- Prices, volumes and money are decimal strings (`"128.50"`), in results and
  in arguments. Never convert them to floating point; pass them back exactly.
- Every tool that returns data declares the schema of its result. A list
  comes in the structured result under `result`.
- `get_symbol` gives the rules of one instrument: `tick_size`, `volume_step`,
  `volume_min`, `volume_max`, the allowed filling modes and validities
  (`time_in_force_modes`) and the trading phase. Read it before building an
  order.
- `get_symbol_margin` and `get_symbol_profit` are the terminal's own
  calculators: the margin one order would need, and the profit (negative: the
  loss) of a trade between two prices. They send nothing and reserve nothing.
- `get_bars` and `get_ticks` take a date range, never a quantity. Bars are
  closed bars only, oldest first: read `page` 1, then every page up to
  `total_pages`; an empty page is not the end. Ticks: repeat the call with
  `cursor` set to the last `next_cursor` until it is null. `kind` is `TRADE`
  (deals, the default), `INFO` (changes of the best bid or ask) or `ALL`;
  keep it the same for every page.
- `list_open_orders` and `get_order` show the bridge's journal.
  `list_positions` shows the terminal's open positions, each with its
  `ticket`. `list_history_orders` and `list_history_deals` show the
  terminal's history. Each list takes `symbol`; the history lists also take
  `position_ticket`, to read one position's orders and deals.

## Trading

Trading tools act on a real broker account: an order the bridge accepts is
sent to the market.

- Confirm with the user before `submit_order`, `amend_order`, `cancel_order`,
  `replace_order`, `amend_position`, `close_position_by`, `activate_account`,
  `activate_kill_switch` and `rearm_kill_switch`, unless the user already
  gave that exact instruction.
- Use `check_order` first; it sends nothing to the market.
- `get_account` says whether the account nets positions (`NETTING`, one per
  symbol) or hedges them (`HEDGING`, several per symbol). On a hedging
  account an opposite order opens a new position: to close one, send
  `submit_order` with its `position_ticket`, or close two opposite positions
  against each other with `close_position_by`. Both need confirmation like
  any order.
- `amend_position` sets a position's `stop_loss` and `take_profit`; leave a
  field out to keep it, send null to remove it. Confirm it with the user
  first: removing a stop loss leaves the position unprotected.
- A `STOP_LIMIT` order needs `price` (the stop) and `stop_limit_price` (the
  limit placed once the stop trades); no other type takes `stop_limit_price`.
  `deviation` (points) is for `MARKET` orders only. `GTD` and `GTD_DAY` need
  `expiration`. A field that does not fit the order is a `ValidationError`.
- Every `submit_order` needs a fresh, unique `client_order_id`. Repeating a
  call with the same id and payload is safe and returns the first order. If a
  call fails or times out, repeat it with the same id; never invent a new id
  for the same intent, or the order may be sent twice.
- An order the trade server rejected is not an error: `submit_order` succeeds
  and returns the order with `state` `REJECTED` and a `reason`.
- An order in state `UNKNOWN` means the bridge could not confirm what the
  terminal did. Do not resubmit. Read it again with `get_order` and tell the
  operator; the symbol stays blocked until it is reconciled.
- The bridge enforces its own limits (volume per order, open notional, daily
  loss, orders per minute). A refusal from a limit is final; do not split an
  order to get around it.
- `activate_kill_switch` only escalates.
  `rearm_kill_switch` is the operator's decision, not yours.
- `list_accounts` shows the accounts the operator registered; `get_account`
  says which one is active. `activate_account` logs the terminal in to
  another one. Never call it unless the user asked for that exact account:
  every later order goes to it. It is refused while the current account has
  open or unconfirmed orders or open positions; tell the user, do not close
  them yourself to make room.
- `heartbeat` arms the dead-man switch. Once armed, open orders are canceled
  when heartbeats stop. Do not call it unless you will keep calling it.

## Errors

A failed call returns the bridge's problem document (RFC 9457) as JSON:

- `status`: the HTTP status code.
- `code`: the machine-readable kind, for example `OrderNotFound`,
  `IdempotencyConflict`, `ValidationError`, `TerminalUnavailable`. `type`
  names the same kind as a URN.
- `detail`: what went wrong this time, for a person. Report it; do not parse it.
- `retryable`: repeat the same call only when this is true. A 503 also
  carries `retry_after_seconds`; wait that long first.
- `errors`: on a `ValidationError` (422), one entry per invalid argument,
  located by `pointer` (a body field) or by `in` and `parameter`.
- `mt5_retcode`, `mt5_last_error`: what the terminal reported, or null.

An error that is plain text instead of JSON came from the adapter itself: the
bridge could not be reached, did not answer in time, or an argument is missing.
