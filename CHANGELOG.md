# Changelog

One section per release, newest first, written by `make bump` from the commit
messages (docs/release.md). An entry with the scope **contract** changes the
REST, WebSocket or gRPC contract.

## v1.6.0 (2026-12-09)

### Feat

- **contract**: a bar carries the exchange volume beside the tick volume (#17)
- **contract**: the ticks channel publishes every tick with its flags (#16)

## v1.5.0 (2026-12-09)

### Feat

- **contract**: a tick carries the terminal's raw flags (#14)

## v1.4.1 (2026-12-02)

### Fix

- **core**: a quote stamped ahead by no more than the clock drift bounds a market order (#12)

## v1.4.0 (2026-11-30)

### Feat

- **contract**: a symbol that declares no session has an unknown phase (#10)

## v1.3.1 (2026-11-29)

### Fix

- **core**: count the open notional by the value of a point, and read autotrading off as a refusal (#8)

## v1.3.0 (2026-11-29)

### Feat

- **contract**: read accounts from openbao and switch between them
- **contract**: support hedging accounts and position protections
- **contract**: add stop-limit orders, deviation, gtd_day and position records
- **contract**: add margin and profit calculators, tick kinds and depth release

### Fix

- **mt5**: read symbol flags by their own MQL5 values
- **core**: reconcile an unknown close-by from its deals and positions
- **mt5**: answer IOC and FOK validities without calling the terminal
- **core**: leave the order being decided out of its own limits

## v1.2.0 (2026-11-28)

### Feat

- **mcp**: return structured results and let the operator choose the tool set (#4)

## v1.1.0 (2026-11-28)

### Feat

- **contract**: a tick carries the side that took liquidity

### Fix

- **mt5**: list every symbol and keep bars inside the range asked
- **deploy**: take the install user from the session, not from USERDOMAIN

## v1.0.0 (2026-11-15)

### Feat

- **contract**: read bars and ticks by date range, in pages
- **mcp**: add an mcp adapter that exposes the contract to ai agents
- **contract**: add a gRPC API next to REST and the WebSocket stream
- **contract**: publish logs, audit entries and stream messages as OCSF events
- **core**: add the OpenTelemetry observability layer
- **contract**: report every error as an RFC 9457 problem document
- **deploy**: add the Windows install and start scripts
- **api**: serve the REST routes and the WebSocket stream
- **core**: add the order service, the journal and the safety controls
- **mt5**: add the terminal client port, the real client and the fake terminal
- **contract**: define the REST and WebSocket contract
