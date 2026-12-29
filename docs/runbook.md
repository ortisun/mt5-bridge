# MT5 Bridge Runbook

Operator procedures for the bridge. The Windows/UTM deployment below was
validated on the Rico-DEMO account in September 2026; live accounts remain
out of scope. Citations such as `plan §107` or `audit F1` are explained in
[design-rules.md](design-rules.md).

## VM restart

The bridge's state (`OrderJournal`, `SequenceLog`, `KillSwitch`,
`poller_cursors`, `daily_loss_baseline`) lives in one VM-local SQLite (WAL)
file, so a restart of the bridge process — or of the VM itself — does not
lose it. On startup, `main.boot()` runs `verify_netting_mode` (hard failure
on a mismatch between the terminal's reported account mode and the
deployment's expectation) and then `reconcile_on_boot`, which resolves any
order left in `RECEIVED` by a prior crash against the terminal's own
`orders_get`/`history_orders_get`. Do not delete or replace the SQLite file
to "clear" a bad state: that discards the kill-switch's persisted arming,
the journal's idempotency record, and the daily-loss baseline, which is the
one thing standing between a restart and either a duplicate order or a
forgiven loss. After a restart, check `GET /v1/health` before assuming the
bridge is usable: `terminal_connected`, `algo_trading_enabled`, and
`clock_drift_within_threshold` must all be true, and `kill_switch_state`
must be `NORMAL` (a restart never clears an armed kill switch by design).

A guest paused with its host (the Mac slept on 2026-11-30) comes back with its
clock behind, by 5,154 seconds that day, and the bridge refuses every order
while the drift is past its threshold. The guest's time service found no data
from `time.windows.com`; it was pointed at public servers, and keeps its clock
from them:

```powershell
w32tm /config /manualpeerlist:"a.st1.ntp.br,0x8 pool.ntp.org,0x8 time.cloudflare.com,0x8" /syncfromflags:manual /reliable:no /update
net stop w32time; net start w32time; w32tm /resync /force
```

After a pause, run `w32tm /resync /force` and wait for
`clock_drift_within_threshold` to be true.

## A lagging M1 history

On December 29, 2026, the 13:28 São Paulo read of WDOF27 and WDO$N ended
at the 12:49 bar. A second read recovered all 38 missing minutes and
revised the 12:49 close and volume. Compare the last few bars as well as
the end time when refreshing a local copy.

The bridge selects the symbol in Market Watch before reading bars.
For an M1 page ending at or after the previous minute boundary,
`GET /v1/bars` and gRPC `ListBars` check a short trailing range against
trade ticks. The bridge reads the whole page again after 100 ms, even if
the tick history has yet to load. A trade in a missing minute and a tick
at or after its close establish that the bar is due. If that bar or a
previously seen bar is still missing, the bridge repeats the read after
300 ms and 600 ms. The worker is available between attempts.

A persistent discrepancy returns `TerminalUnavailable`. Retry the same
page after five seconds. Check the symbol's latest tick and its trade
history if the discrepancy persists. A quiet interval can still be empty.
If both histories stop together, this check alone cannot prove a gap.
It does not check interior gaps or reconstruct prices from trades.

## Limits and the live environment

The limits come from the environment at boot and change only with a restart.
`GET /v1/limits` (gRPC `GetLimits`, MCP `get_limits`) returns them as loaded:
the allowlist, the volume per order, the order rate, the open notional, the
daily loss and the position limit per root. A null allowlist permits every
symbol the terminal exposes; null position limits cap no root.

| Variable | Default (demo and paper only) |
| --- | --- |
| `MT5_BRIDGE_SYMBOL_ALLOWLIST` | unset: every symbol |
| `MT5_BRIDGE_MAX_VOLUME_PER_ORDER` | 10 |
| `MT5_BRIDGE_MAX_ORDERS_PER_MINUTE` | 20 |
| `MT5_BRIDGE_MAX_OPEN_NOTIONAL` | 1000000 |
| `MT5_BRIDGE_MAX_DAILY_LOSS` | 50000 |
| `MT5_BRIDGE_MAX_MARGIN_RATIO` | unset: no margin cap |
| `MT5_BRIDGE_POSITION_LIMITS` | unset: no root capped |

`MT5_BRIDGE_MAX_MARGIN_RATIO` (above zero, at most 1) caps the margin: the
margin in use, as the terminal reports it, plus the new order's margin, from
the terminal's calculator at the price that bounds the order's exposure,
may not pass that share of the equity (`margin: 400 in use and 105 for this
order exceed max_margin_ratio 0.5 of equity 1000`). It is read in the
worker command that sends; a calculator or account that cannot answer
refuses the order, and so does an equity of zero or less. A resting order
counts only as far as the broker reserves margin for it, so the position
limit and the open notional bound the resting orders. A `MARKET` close of a
named position, a close-by and `FLATTEN` are not held to it; an order
that reduces a netting position without naming it is asked about as if it
opened one, so near the cap name the position. Not yet
checked on the Rico demo terminal: what `order_calc_margin` answers for a
WIN or WDO contract, and whether B3 pending orders reserve margin.

The order rate counts the orders of the last minute that reached the
terminal or may still: an order the bridge refused before handing it to
the terminal does not count, so a client looping on refusals does not use
up the minute. One the terminal or the exchange rejected counts, and so
does every row written before this rule (the journal could not tell).
Each order is journaled with the login it was received for, and the rate
counts only the active account's orders, so it restarts with an account
switch. A row written before the journal recorded the login counts for
every account.

Every number must be above zero, and the order rate a whole number, in any
environment; anything else stops the boot. With `MT5_BRIDGE_ENVIRONMENT=live`
the defaults do not apply: the bridge refuses to start unless all seven are
set, and unless every allowlisted symbol belongs to a root of
`MT5_BRIDGE_POSITION_LIMITS`, and it refuses `MT5_BRIDGE_POSITION_ACCOUNTING=HEDGING`
([Hedging accounts](#hedging-accounts)). The defaults were sized for a demo account and
would guard a real one by accident. These checks run before the bridge
reaches the terminal; the error names each missing variable or uncapped
symbol.

## Amending a working order

`PATCH /v1/orders/{client_order_id}` passes the controls of a new order.
The kill switch in any state but `NORMAL`, an account switch in progress and
an `UNKNOWN` order of the same symbol refuse it with `409 amend-refused`; a
clock drift over its threshold is `503 clock-drift-exceeded` and a dropped
terminal `503 terminal-unavailable`. Nothing reaches the terminal then, and
the order is unchanged.

An amend that moves `price` or `stop_limit_price` is also checked by the
limits as a new order of the same volume at the new price; the order's old
exposure is left out, so moving an order does not count it twice. A
`STOP_LIMIT` order counts at the higher of its two prices. Once the terminal
accepts the amend, the journal counts the order at the new price. While the
answer is awaited it counts the higher of the old and new prices, and keeps
that figure if the answer is lost (the order turns `UNKNOWN`) or is
`PLACED` (accepted, not yet applied); a refusal from the terminal puts the
old prices back. One amend of an order runs at a time: a second one sent
before the first is answered is `409 order-state-conflict`. An order that
fills or is canceled while its amend is in flight keeps that state. Not yet
checked on the Rico demo terminal: which answer a B3 amend gets, `DONE` or
`PLACED`. An amend of only the stop loss,
the take profit or the expiry changes no exposure and skips the limits.

## Daily-loss baseline and unpriced MARKET orders (audit F1/F2)

`LimitsGuard`'s daily-loss baseline is now a persisted, account-bound,
trading-day figure (`daily_loss_baseline` table), not a value reseeded from
current equity at every boot. `MT5_BRIDGE_TRADING_DAY_TIME_ZONE` (default
`America/Sao_Paulo`, B3's own trading day) defines the rollover boundary
explicitly. If the persisted row belongs to a different account than the one
the terminal just bound to, boot does not overwrite it and does not use it
either: `LimitsGuard` fails closed (rejects every new, risk-increasing
submission) until an operator resolves the mismatch — check the boot log for
"daily-loss baseline unavailable" and either restore the correct account or
clear the row deliberately (an intentional, recorded action, not an automatic
fallback). A daily-loss figure the bridge has not refreshed within
`MT5_BRIDGE_EQUITY_MAX_AGE_SECONDS` (default 30s) fails closed the same way.

The baseline also rolls over while the bridge runs: the first equity reading
of a new trading day stores that day's baseline (the equity read then) and
the loss counts from it; a restart is no longer needed for that. The day only
moves forward, and not while the measured clock drift exceeds
`MT5_BRIDGE_CLOCK_DRIFT_THRESHOLD_SECONDS`: a guest clock stepped back across
midnight, or far off after a Mac sleep, would otherwise store a baseline in
the middle of a day and forgive the loss already taken. A stored baseline is
never replaced by an earlier day's. A baseline of another account stays
unavailable across the rollover; only a restart re-reads it.

Not yet checked on the Rico demo terminal: whether the broker posts B3's
daily settlement (ajuste) or fees to equity after midnight. If it does, that
movement counts toward the new day's loss, from the baseline taken at the
first reading after midnight.

A loss at `MT5_BRIDGE_MAX_DAILY_LOSS` is a latch, not a threshold. The equity
reading that shows it (every `MT5_BRIDGE_EQUITY_SNAPSHOT_INTERVAL_SECONDS`)
escalates the kill switch to `HALTED`, with the reason `daily loss <loss>
reached max_daily_loss <limit> on trading day <day>`. The switch is
persisted, so the halt holds when equity recovers, across a restart and
across the day's end; the closing orders that pass any kill-switch state
still pass (see "Rearming the kill switch"). A higher state already in force
(`CANCELED_ALL`, `FLATTENED`) is kept. A reading the bridge cannot trust (a
baseline of another account) never latches; `LimitsGuard` refuses every new
order on it instead. Rearm only once the loss is understood: a rearm on the
same day with the loss still at the limit latches again at the next reading;
after the day rolled over, the loss counts from the new day's baseline. An
account switch is refused while the switch is engaged, so on the day of a
latch the account can only be switched within one snapshot interval of a
rearm; switch the next day instead.

The open notional is money in the account currency: an order counts
`volume * price * point value`, the point value being the symbol's
`tick_value / tick_size` as the terminal reports it, recorded with the order so
a restart counts the same figure. It is 1 for a share and 0.20 for WINZ26 and
10 for WDOZ26 (read on the Rico demo terminal on 2026-11-29), so one WINZ26 at
177,635 counts 35,527 and one WDOZ26 at 5,400 counts 54,000; before this the
bridge counted 177,635 and 5,400. A symbol whose tick value the terminal does
not report yet refuses the order.

The cap covers what is held too. In the worker command that sends, the
bridge adds the positions the terminal reports, each at
`volume * current price * point value`, to the working orders and the new
order (`order would exceed max_open_notional: 0 in orders, 42.00 in
positions, 63.00 with this order, exceeds 50`). An amend that moves a price
is checked the same way. A position whose point value the terminal does not
report refuses the order. A `MARKET` close of a named position, a close-by
and `FLATTEN` are not held to it. Before this rule a filled order left the
count, so the cap bounded only resting orders. Size the cap for the gross
exposure the account may carry. Not yet read on the guest: the tick value
of DI1, whose price is a rate, so do not rely on this cap for DI1 until
then.

A MARKET order now needs a fresh quote (`MT5_BRIDGE_QUOTE_MAX_AGE_SECONDS`,
default 5s) to bound its notional for the max-open-notional check; a missing
or stale quote for the requested symbol rejects the order before it ever
reaches the terminal (`GET /v1/orders/{client_order_id}`'s `reason` names
which). A quote stamped after the bridge's clock by no more than
`MT5_BRIDGE_CLOCK_DRIFT_THRESHOLD_SECONDS` (default 2s) counts as fresh: the
trade server stamps ticks by its own clock, which the guest's may trail by a
fraction of a second; one further ahead is refused as future-dated. This is a pre-trade gate, not a live-feed requirement: once
`ticks`/`bars` polling is running normally for the symbol, quotes stay fresh
on their own.

None of this blocks `POST /v1/kill-switch {"action": "FLATTEN"}` (plan §107
EmergencyReductionPolicy). FLATTEN first cancels every working order, so none
can fill against the flat account, then sends one closing `MARKET` order per
open position. Those orders skip every `LimitsGuard` rule (allowlist, volume
per order, orders per minute, open notional, daily loss, stale evidence),
the fresh-quote rule, clock drift, the per-symbol `UNKNOWN` block, the
position limit and an unknown point value: each of these is exactly when the
account may need to be flat. Only a disconnected terminal (the answer is
503, and the switch is `FLATTENED` all the same) or an account switch in
progress stops them. The answer lists the tickets canceled and not canceled,
the closing orders with their states, and `flat`: true only when the
terminal then reports no position. When `flat` is not true, send `FLATTEN`
again once the terminal is back; each one closes what is still open.

## Position limit per root

`MT5_BRIDGE_POSITION_LIMITS` caps, for each futures root, the contracts that
may be held on one side: `{"WIN": {"max_position": 2}}`. A root covers itself
and its dated contracts (`WIN` covers `WINZ26` and `WING27`, so a roll counts
the old and the new contract together). Roots may not cover one another
(`WIN` and `WINZ26` together are refused), and a stock root is not meant
here: `PETR` would also cover options such as `PETRF30`. Unset, positions are
not limited.

The check runs last, in the same worker command as the send. It reads the
journal's entries still in flight (`RECEIVED`, open, `UNKNOWN`), the orders
resting at the terminal (also those placed by hand or by another program)
and the positions, and adds up a side's worst case symbol by symbol: each
symbol's position on that side, net of its opposite position on a netting
account and never below zero, plus every order of that side as if it
filled. On a hedging account an opposite position offsets nothing. An order
is refused when it would raise its side above the limit, journaled
`REJECTED` with the reason, for example `position limit of WIN: worst case
long 3 exceeds max_position 2`.

Once the variable is set:

- a symbol no root covers is refused (`no position limit covers PETR4`);
- orders or positions the terminal cannot report refuse the order;
- an order that does not raise its side's worst case always goes, so a
  position above the limit (opened outside the bridge, or before the limit
  was lowered) can always be reduced;
- a `MARKET` order that names the position it closes (`position_ticket`), a
  close-by and `FLATTEN`'s own orders are not checked; a resting order that
  names a position is counted like any other, because it can fill after the
  position closed some other way.

The count leans to refusing: a partly filled order counts its whole volume
beside the position it already changed, and a request still being checked
holds its place, so two orders sent at once near the limit can both be
refused. A malformed value stops the boot.

Three more caps per root are optional:
`{"WIN": {"max_position": 2, "max_order": 1, "max_traded_per_day": 20,
"window": "09:05-17:45"}}`.

- `max_order`: the contracts of one order (`order size of WIN: 3 exceeds
  max_order 2`). Checked before the terminal is read.
- `max_traded_per_day`: the contracts of the root traded since midnight of
  the trading day (`MT5_BRIDGE_TRADING_DAY_TIME_ZONE`), entries and exits on
  both sides, read from the terminal's deals, so trades made by hand or by
  another program count too. Every working order of the root counts as if
  it filled. The order is refused when the total with it would pass the cap
  (`traded per day of WIN: 18 traded and 2 working, 21 with this order,
  exceeds max_traded_per_day 20`). Deals the terminal cannot report refuse
  the order. Not yet checked on the Rico demo terminal: whether a range with
  no deals answers an empty list or `None` with no error; the bridge reads
  both as no deals.
- `window`: the local times, in the trading-day zone, Monday to Friday, in
  which an order may add exposure to the root; the end is excluded. Outside
  it the order is refused (`outside the trading window of WIN: 09:05-17:45
  Monday to Friday, it is Tue 19:13 -03`), and so is an amend of a working
  order of the root. The bridge knows no holidays: on a B3 holiday the
  window is open and the terminal refuses the order instead. The real
  terminal reports every trading phase `UNKNOWN`, so this window is the only
  session rule the bridge applies.

The orders that pass the position limit (a `MARKET` close of a named
position, a close-by, `FLATTEN`) pass these three as well, and their deals
still count toward the day.

## Disconnected terminal

`GET /v1/terminal` reports `terminal_info().connected` fresh on every call.
The WS `status` channel now also reports it (`terminal_connected`, alongside
`kill_switch_state`): every status message carries both fields, so a status
subscriber genuinely knows the connection state without polling `/v1/terminal`.
A background watchdog (`core.terminal_watchdog`, polled at
`MT5_BRIDGE_WATCHDOG_POLL_INTERVAL_SECONDS`, default 5s) detects a dropped
terminal, attempts to re-establish the session with bounded exponential
backoff (`MT5_BRIDGE_WATCHDOG_BACKOFF_BASE_SECONDS`/`_MAX_SECONDS`, defaults
1s/60s), and publishes the transition on `status`. While the watchdog reports
disconnected, `OrderService.submit_order` rejects every submission with reason
`"terminal disconnected"` before any terminal round trip — unconditionally,
including `FLATTEN`'s `emergency_reduction` path, since a disconnected
terminal cannot honor any command regardless of intent. The bridge still does
not assume any order's state changed during a disconnection and does not
resend anything, ever.

Confirm the terminal application is actually running and logged in in the
VM's interactive desktop session (a Session 0 service cannot see it — this is
why 072 requires auto-logon + "run at logon", not a Windows service). Once
the terminal reconnects (the watchdog's own reconnect succeeds, or an operator
restarts the terminal and the next watchdog tick observes it), call
`POST /v1/heartbeat` to keep the
dead-man switch armed, then reconcile: pull `GET /v1/orders` and compare
against what the last-known state was before the gap. Do not manually
resubmit an order believed lost; query `GET /v1/orders/{client_order_id}` by
its known `client_order_id` instead — resubmission is idempotent by design,
but a *new* `client_order_id` for the same intent is not the same order.

## Market Watch and depth subscriptions

The terminal streams quotes and depth only for the symbols in its Market
Watch. The bridge adds a symbol there itself (`symbol_select`) the first
time it reads that symbol's latest tick or depth in a terminal session, so
an operator no longer has to add symbols by hand. `trading_allowed` on
`GET /v1/symbols` comes from the broker's trade mode of the symbol (full,
long only or short only), not from its presence in Market Watch.

Reading a symbol's depth subscribes the terminal to it (`market_book_add`).
The subscription ends (`market_book_release`) once no stream holds the
`book` channel of the symbol and no `GET /v1/book/{symbol}` read it for
`MT5_BRIDGE_BOOK_IDLE_SECONDS` (default 60). A background loop checks every
`MT5_BRIDGE_BOOK_RELEASE_INTERVAL_SECONDS` (default 10). The first read
after a release subscribes again and can answer empty while the first
snapshot arrives.

## Accounts in OpenBao

With `MT5_BRIDGE_SECRET_BACKEND=openbao` the bridge reads its MT5 accounts
from an OpenBao KV v2 engine. Each account is one secret at
`<mount>/<prefix>/accounts/<alias>` (defaults `secret` and `mt5-bridge`)
with the fields `login`, `password` and `server`. An alias is 1 to 64 of
`A-Z a-z 0-9 . _ -`.

```bash
bao kv put -mount=secret mt5-bridge/accounts/demo-main \
  login=12345678 password='...' server=Broker-DEMO
```

The bridge only reads and lists; give its token or AppRole a policy with no
more than that:

```hcl
path "secret/data/mt5-bridge/accounts/*"     { capabilities = ["read"] }
path "secret/metadata/mt5-bridge/accounts"   { capabilities = ["list"] }
path "secret/metadata/mt5-bridge/accounts/*" { capabilities = ["list"] }
```

Set `MT5_BRIDGE_OPENBAO_ADDR` and either `MT5_BRIDGE_OPENBAO_TOKEN` or
`MT5_BRIDGE_OPENBAO_ROLE_ID` and `MT5_BRIDGE_OPENBAO_SECRET_ID` (AppRole: the
bridge logs in on first use and again when the token is refused). The
address must be `https` unless the host is loopback; `MT5_BRIDGE_OPENBAO_CACERT`
names the CA bundle. The token, the `secret_id` and every account password
the bridge reads are redacted from its logs. `MT5_BRIDGE_ACCOUNT` names the
account of the first boot; `MT5_BRIDGE_EXPECTED_LOGIN` and `_SERVER` are not
needed, since each secret names its login and server and boot checks both.

If OpenBao cannot be reached at boot, the bridge does not start. Later,
`GET /v1/accounts` and an activation answer `secret-store-unavailable`
(503, retryable); trading on the active account is not affected, and the
watchdog reconnects with the credentials it already holds.

## Switching accounts

`GET /v1/accounts` lists the catalogue (alias, login, server, which one is
active; never a password). `POST /v1/accounts/{alias}/activate` logs the
terminal in to another account. It is refused (`account-switch-blocked`)
while the current account has anything the bridge must not leave behind:
an order the journal still follows (open, `RECEIVED` or `UNKNOWN`), or an
open order or position at the terminal (read strictly: a terminal that
cannot answer blocks the switch), or a kill switch in any state other than
`NORMAL`. Cancel, reconcile or `FLATTEN` first, then rearm. While the switch
runs every new order is rejected with "account switch in progress".

The new account must pass the boot checks: the environment's trade mode
(`MT5_BRIDGE_ENVIRONMENT`: a demo deployment never reaches a real account),
the declared position accounting, and the login and server of its secret.
If the terminal refuses it or a check fails, the bridge logs back in to the
previous account, checks that it is really there, and answers
`account-switch-refused`. The same happens when the bridge cannot record
the new binding in its database. If even the way back fails, the kill
switch goes to `HALT_NEW_ORDERS`, the terminal session is shut down and
marked disconnected, and the watchdog logs in to the previous account;
rearm only after `GET /v1/account` shows it.

After a switch:

- the daily-loss limit counts from the new account's own baseline for the
  day (one per account, audit F1); switching back finds the first one again;
- the active account is stored in the bridge's database, so a restart logs
  in to it again, whatever `MT5_BRIDGE_ACCOUNT` says. If its secret now
  names another login or server, boot refuses: restore the secret, or, once
  the old account holds nothing, start once with
  `MT5_BRIDGE_ACCOUNT_REBIND=<alias>`;
- the kill switch and the dead-man lease are the bridge's, not the
  account's, and carry over;
- the `account` stream channel publishes the new account, and the audit
  trail records the activation under the account it left. A refused or
  blocked attempt is audited too, with its problem code as the outcome.

## Hedging accounts

A deployment declares how its account keeps positions with
`MT5_BRIDGE_POSITION_ACCOUNTING`: `NETTING` (the default; one position per
symbol, B3 exchange accounts included) or `HEDGING` (one position per
opening order, so a symbol can hold several, long and short at once). Boot
refuses an account whose mode differs from the declared one. Hedging was
added on 2026-11-28 by owner decision; it has run only against the fake
terminal, not against a real hedging account. A `live` bridge therefore
refuses to start with `HEDGING`, until the per-side cap and the close
rules have run on a real hedging account.

On a hedging account an order opposite to an open position opens a second
position unless it names the one it closes:

- `POST /v1/orders` with `position_ticket` closes or reduces that position.
  The order must be on the position's symbol, on the opposite side, for at
  most the volume that other open orders against the position do not
  already close, or it is journaled `REJECTED` with the reason. A `MARKET`
  order that fits only lowers exposure, so the open-notional, daily-loss,
  stale-evidence and fresh-quote rules do not block it (plan §107's
  reduction policy); a resting one keeps every rule, since it can fill after
  the position closed some other way. The kill switch blocks both: in any
  state other than `NORMAL` only `FLATTEN` reduces.
  `position_ticket` works on a netting account too, as the same check.
- `POST /v1/positions/{ticket}/close-by` closes a position against an
  opposite one of the same symbol, for the smaller volume, with no market
  order. It is journaled as an order of type `CLOSE_BY`, idempotent by
  `client_order_id`, and blocked by the kill switch like any order. A
  netting account answers `unsupported-venue-capability`. The terminal's own
  close-by orders are left out of `GET /v1/history/orders`; their `OUT_BY`
  deals are in `GET /v1/history/deals`.
- `FLATTEN` sends one closing order per position, each naming its ticket.

`PATCH /v1/positions/{ticket}` sets a position's stop loss and take profit
on either kind of account (a JSON merge patch: a member left out keeps its
value, `null` removes it). It is allowed in every kill-switch state, since
a protection never adds exposure, and it is audited. A refusal by the trade
server is the problem `trade-request-rejected` with its `mt5_retcode`; after
a `503` the same request can be repeated.

The stream channel `positions` publishes a position when it opens, when its
side, volume, open price or protections change, and once more, as `CLOSED`,
when it is gone.

## Trading-phase evidence and auction participation (audit F4b)

`GET /v1/symbols/{symbol}` reports `trading_phase`
(`CONTINUOUS`/`PRE_OPEN_AUCTION`/`CLOSING_AUCTION`/`HALTED`/`CLOSED`/`UNKNOWN`), a
bridge-side approximation from that symbol's own `trading_allowed` and
declared `sessions` (`core.trading_phase.classify_trading_phase`, using
`MT5_BRIDGE_AUCTION_WINDOW_SECONDS`, default 300) — never a broker-confirmed
exchange phase; qualifying it against B3's actual auction schedule is external
to this bridge (ADR-078). A symbol that declares no session at all is
`UNKNOWN`: the real terminal client declares none, because the `MetaTrader5`
package offers no session API, so against the real terminal every symbol
the terminal lets trade is `UNKNOWN` (until release 1.3.1 it was `CLOSED`,
which on 2026-11-30 kept a client from trading WINZ26 inside its session). A
client then takes the hours of a session from its own calendar. The WS `status` channel publishes a phase-change
event (`symbol`/`trading_phase`) for every symbol a connection already
watches through `ticks`/`bars`/`book`. `GET /v1/health`'s
`auction_participation_supported` is the separate, bridge-wide capability
declaration (`MT5_BRIDGE_AUCTION_PARTICIPATION_SUPPORTED`, default `false`):
a client (a B3 routing gate, for one) should only admit an
`AUCTION`-phase route when this is `true`;
`HALTED` and `CLOSED` stay blocked regardless, and `UNKNOWN` follows the
client's own calendar. Flipping this to `true`
on this deployment is an operator decision that should follow real auction
qualification, not merely enabling the flag.

## A partly filled order

`DONE_PARTIAL` (10010) to `order_send` journals the order `PARTIALLY_FILLED`.
It stays open: the limits count its whole volume, beside the position its
filled part already changed, until the execution poller sees it finish. An
order the terminal moved to its history is over, so one still reported
`PARTIAL` there is read as `CANCELED` (its fills stand in the deals). A
`PARTIALLY_FILLED` order cannot be amended (`409`); cancel and send again. A
close-by answered `DONE_PARTIAL` is `FILLED`: it is in no order list that
could close it later, and the positions show what is left. An `ACKNOWLEDGED`
order that has just filled counts in the orders and the positions until the
poller sees the fill, so near `max_open_notional` an order can be refused
for a few seconds.

## An order is UNKNOWN

`UNKNOWN` means the bridge could not confirm what the terminal did — a
crash between sending and journaling, a lost response on `order_send`,
`cancel_order`, or `modify_order`, a `TIMEOUT` (10012) answer to
`order_send`, which does not say whether the request reached the trade
server, or a boot-reconciliation match that was not unique. It blocks new orders on the same instrument until resolved.
Do not treat `UNKNOWN` as either "probably filled" or "probably not sent."
Query the terminal directly: `GET /v1/orders/{client_order_id}` reports the
last known `ticket`; if one was recorded, check `GET /v1/positions` and
`GET /v1/history/deals?from_epoch=...&to_epoch=...` around that window for
a deal against that ticket. Once the true outcome is established outside
the bridge (by this manual check), the owning system (the client's OMS,
per plan §56) records the resolution; the bridge itself
never auto-resolves an `UNKNOWN` order into a guess. An operator can ask the
bridge to re-examine one entry with `POST /v1/orders/{client_order_id}/reconcile`
(audited): a known ticket takes the terminal's state; an entry without a
ticket takes a unique magic+tag candidate, or becomes `REJECTED` only when the
terminal holds no order or deal with this bridge's magic in a window covering
the entry. A close-by (`order_type` `CLOSE_BY`) is not in the terminal's
order lists, so it is decided from what it leaves behind: `FILLED` when one
order left an `OUT_BY` deal on each of its two positions, `REJECTED` when both
positions are still open and no `OUT_BY` deal names either. Boot
reconciliation decides a crashed close-by the same way. Anything else stays
`UNKNOWN` and keeps the symbol blocked.

When reconciliation cannot decide it, settle it by hand once the outcome is
known outside the bridge: `POST /v1/orders/{client_order_id}/resolve` with
`{"state": "FILLED" | "CANCELED" | "REJECTED" | "EXPIRED", "reason": "..."}`
(operator; gRPC `ResolveOrder`, MCP `resolve_order`). The bridge records the
state given, with `resolved by the operator: <reason>`, in the journal and the
audit log; it checks nothing against the terminal, so read the positions and
deals first. Only an `UNKNOWN` order can be resolved (`409` otherwise). A
resolution unblocks the symbol and, once no `UNKNOWN` order is left, the rearm
of the kill switch.

## Rearming the kill switch

`POST /v1/kill-switch` only escalates (`HALT_NEW_ORDERS` → `CANCEL_ALL` →
`FLATTEN`); it never lowers the state. The only way back to `NORMAL` is
`DELETE /v1/kill-switch?reason=...` — by design, no automatic rule rearms it.
The reason (1 to 500 characters) is required; it becomes the state's reason
(`rearmed: <reason>`) and is written to the audit log. The rearm is refused
(`409 rearm-refused`, the switch unchanged) while any order is `UNKNOWN`:
the limits would count exposure that is not known. Reconcile those orders
first, or resolve them by hand ([An order is UNKNOWN](#an-order-is-unknown)).
While it is engaged, in any state, two kinds of order still pass because
they only lower exposure: a `MARKET` order that names the position it
closes (`position_ticket`, for at most the volume no other open order
already closes) and a close-by. A client whose switch latched can therefore
leave its position without a rearm; a resting close, an order without a
ticket and any order that opens exposure stay refused.
No working order can be amended while the switch is engaged, not even its
stop loss or take profit (`409 amend-refused`); cancel it instead, which
every state allows.
Before rearming: confirm what triggered it (dead-man switch expiry, the
daily-loss latch, a manual `HALT`/`CANCEL_ALL`/`FLATTEN`, or an automatic
rule upstream),
confirm `GET /v1/orders` and `GET /v1/positions` reflect a reconciled,
understood state (a `FLATTEN` is a best-effort reduction attempt, not a
confirmed flat position — check it landed), and confirm the condition that
triggered the halt no longer holds. A dead-man expiry fires once per lease:
after its CANCEL_ALL the switch stays disarmed until the next heartbeat,
so the rearm holds.

The lease is kept in the bridge database, so a restart does not forget it.
A client that dies while the bridge is down has its orders canceled at the
first sweep after boot, once the deadline has passed; boot logs the
deadline of a kept lease. The other side of this: a session that ended
without `DELETE /v1/heartbeat` and was followed by a restart (a VM restart
overnight, say) latches `CANCEL_ALL` at the first sweep. Release the lease
at the end of every session.

`MT5_BRIDGE_REQUIRE_LEASE=true` (default `false`) makes the lease a
precondition: an order that adds exposure, and an amend, is refused
(`no live dead-man lease: send a heartbeat first`) unless a lease is armed
and not expired, checked again in the worker command that sends. Whatever
such an order opens is then canceled if its client stops. A `MARKET` close
of a named position, a close-by and `FLATTEN` need no lease; a resting close
(a `LIMIT` naming the position) does. A replace cancels the working order
first and then sends the new one, which is refused without a lease or
outside a trading window (`CANCELED_NEW_REJECTED`); amend instead when only
the price changes.

A client that ends its work normally (a session that closed, a process that
stops on purpose) calls `DELETE /v1/heartbeat` before it goes quiet. That
releases the lease, so its silence afterwards does not engage `CANCEL_ALL`
and the next session does not start with the kill switch latched. The answer
says what the release found: `RELEASED`, `NONE` (no lease was armed) or
`EXPIRED` (the client was already silent past the timeout; the lease is
kept and the sweep cancels the open orders as for any expiry). Releasing
leaves the kill switch and every order as they are. Rearming does not restart pollers or
clear `UNKNOWN` orders; it only allows new submissions again.

## AI agents (MCP)

Agents reach the bridge through `mt5-bridge-mcp`, which runs on the agent's
machine ([mcp.md](mcp.md)). For the bridge it is one more HTTP client: the
limits, the kill switch and the dead-man switch apply to it as to any other.
Its write calls are in the audit log, from the address of the machine the
adapter runs on; the bridge does not tell one client from another.

- **What an agent may do** is the adapter's `MT5_BRIDGE_MCP_TOOLS`, set where
  the host starts it: `read` (the default) sends nothing to the market, `trade` adds the
  order tools and the kill switch, `all` adds rearming the kill switch and
  reconciling an order. Give an agent `trade` at most, so that both stay
  with the operator. This narrows what the agent is offered; it does not stop
  anyone who can reach the bridge.
- **To stop an agent at once**, activate the kill switch from outside the
  agent: `curl -X POST http://<bridge>:8765/v1/kill-switch -H 'content-type:
  application/json' -d '{"action": "CANCEL_ALL"}'` halts new orders and
  cancels the open ones. Then remove the server from the host (in Claude
  Code, `claude mcp remove mt5-bridge`). Rearm only after reading
  [Rearming the kill switch](#rearming-the-kill-switch).
- **An order an agent left `UNKNOWN`** is handled as any other
  ([An order is UNKNOWN](#an-order-is-unknown)); the agent is told not to
  resubmit it under a new id.
- **The dead-man switch** does not protect orders an agent leaves open: an
  agent cannot send heartbeats between its turns, so `heartbeat` is in the
  operator's set (`all`), not in `trade`.

## Traces, metrics and logs

[observability.md](observability.md) lists the variables, the span names and
the metric names. What an operator needs day to day:

- Metrics: `GET /v1/metrics` (Prometheus text) always works and needs no
  configuration. Besides the kill-switch, dead-man, terminal and poll gauges
  it has `http_server_request_duration_seconds` and
  `http_server_active_requests`.
- Finding the trace of a failed request: the console log line of the failure
  has `trace_id` and `span_id` whenever it was written inside a request. With
  trace export on, search the backend for that trace id; the trace shows the
  request, the order operation, the wait for the terminal worker and the
  terminal call. A client that sends a `traceparent` header sees the bridge's
  spans under its own.
- Turning export on or off: set or remove `OTEL_TRACES_EXPORTER`,
  `OTEL_METRICS_EXPORTER`, `OTEL_LOGS_EXPORTER` and
  `OTEL_EXPORTER_OTLP_ENDPOINT` in `config\bridge.env` and restart the
  bridge. Left unset, nothing is exported.
- The collector is down: the bridge keeps serving. The exporter logs its
  failed attempts on the console and drops what it could not send; nothing is
  replayed later.
- `otlp` selected but no endpoint set: the signal stays off and the boot log
  has a warning that names the missing variable.
- At shutdown the bridge flushes what is still queued, for at most five
  seconds per signal. A process that is killed loses its queued spans and
  log records; the console log is not affected.

## Windows/UTM deployment

The guest runs Windows 11 on Apple Silicon; the terminal and the pinned
`MetaTrader5` wheel run as x64 under emulation with uv-managed x64 CPython
3.14. `C:\mt5-bridge` holds `app\` (a copy of this repository),
`config\bridge.env`, `tls\`, `data\` (the SQLite journal) and `logs\`;
`deploy\install-windows.ps1 -BindAddress <VM IP>` syncs the environment,
restricts the tree to the operator, Administrators and SYSTEM, admits the
bridge port only from the host, and registers the at-logon tasks
`mt5-terminal` and `mt5-bridge` in the interactive session.
A redeploy replaces only `app\`.

- Credentials: none in `bridge.env`. The bridge attaches to the terminal the
  operator logged into; boot refuses another login/server
  (`MT5_BRIDGE_EXPECTED_LOGIN`/`_SERVER`), a non-DEMO account in `demo` or
  `paper`, or a hedging account.
- Access: the API has no client authentication. The firewall rule (the bridge
  port, only from the host address) and the bind address are the access
  control.
- Auto-logon needs the Windows password, so the operator configures it
  (Sysinternals Autologon stores it encrypted); without it the tasks start
  only after a manual logon.
- Transport: the bridge binds the VM address over TLS today; the host pins
  `~/.config/mt5-bridge/bridge-cert.pem`. TLS is an operator choice,
  not a requirement (2026-09-29 user decision): `serve_options` (`main.py`)
  serves plain HTTP on any host when `MT5_BRIDGE_TLS_CERTFILE`/`_KEYFILE` are
  unset, and switching this running VM to plaintext is a deliberate operator
  step that requires redeploying `app\`,
  never a silent effect of removing the files on disk.
  Check `curl --cacert <cert> https://<VM IP>:8765/v1/health`
  (drop `--cacert` and use `http://` if this deployment switches to plaintext).
- Time: the Rico-DEMO terminal reports its server's wall clock as epochs;
  `MT5_BRIDGE_TERMINAL_TIME_ZONE=America/Sao_Paulo` converts them to true UTC
  once. After any broker or terminal change, compare the first M1 bar of a
  B3 session with its 10:00 America/Sao_Paulo open before trusting times.
- The bridge trades on the Rico-DEMO account only (2026-09-26, M8/075
  paper trading): terminal Algo Trading on and, in `bridge.env`,
  allowlist `PETR4,VALE3`, at most 100 shares
  per order, 10 orders/minute, R$20,000 open notional, R$2,000 daily loss.
  Boot still refuses any non-DEMO account; a live account needs a new decision.
- Demo validation: a client-side integration suite run against the demo
  guest; resting-order flows skip while B3 is
  closed (all 9 passed in B3 hours on 2026-09-28).
- Depth: the bridge subscribes a symbol with `market_book_add` on its first
  book request after each terminal (re)attach, so that first answer can be
  empty; an empty book afterwards means the broker publishes none right now.
- Logs: `main()` now disables uvicorn's own logging configuration
  (`log_config=None`) so every uvicorn record propagates to root, where a
  redaction filter scrubs the terminal password (when the bridge logs in
  itself) before anything is written; uvicorn's access/error lines lose their own colored formatting as
  a result (a cosmetic change, not a functional one). This deployment has not
  been redeployed with this change yet — redeploying `app\` (see above) is a
  required operator step before it takes effect on the Rico-DEMO VM.
