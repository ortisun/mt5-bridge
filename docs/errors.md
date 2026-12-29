# Errors

Every 4xx and 5xx response of the REST API is a Problem Details document
([RFC 9457](https://www.rfc-editor.org/rfc/rfc9457)) sent as
`application/problem+json`. The schema is `Problem` in
[`contracts/mt5_bridge/openapi.yaml`](../contracts/mt5_bridge/openapi.yaml);
the catalogue of types is `CATALOGUE` in
[`src/mt5_bridge/api/errors.py`](../src/mt5_bridge/api/errors.py), and a test
fails when the table below and that catalogue disagree. The gRPC API reports
the same problem types; see [gRPC](#grpc).

## Example

```http
HTTP/1.1 503 Service Unavailable
Content-Type: application/problem+json
Retry-After: 5

{
  "type": "urn:mt5-bridge:problem:terminal-unavailable",
  "title": "Terminal unavailable",
  "status": 503,
  "detail": "terminal is not connected",
  "instance": "/v1/account",
  "code": "TerminalUnavailable",
  "retryable": true,
  "mt5_retcode": null,
  "mt5_last_error": null
}
```

## Members

| Member | From | Meaning |
| --- | --- | --- |
| `type` | RFC 9457 | Identifies the kind of problem. Compare it as a string; it is not a link. |
| `title` | RFC 9457 | Short summary of the kind. The same for every occurrence. |
| `status` | RFC 9457 | The HTTP status code of the response. |
| `detail` | RFC 9457 | What went wrong this time, for a person. Do not parse it. |
| `instance` | RFC 9457 | The path of the request that failed, without the query string. |
| `code` | bridge | Machine-readable name of the kind, one per `type`. |
| `retryable` | bridge | `true` when the same request can succeed later. |
| `mt5_retcode` | bridge | The trade-server return code, or `null`. |
| `mt5_last_error` | bridge | The terminal's last error, or `null`. |
| `errors` | bridge | Only on a validation problem: one entry per invalid value. |

`type` and `code` name the same thing. Switch on either; `type` is the
standard member. A client must ignore members it does not know.

A rejection by the trade server is not a problem document. `POST /v1/orders`
answers `201` with an order whose `state` is `REJECTED` and whose `reason`
says why; the HTTP request itself succeeded. `POST
/v1/positions/{ticket}/close-by` answers the same way. A request that has
no order of its own, `PATCH /v1/positions/{ticket}`, has nothing to record
a rejection in: there the refusal is the problem `trade-request-rejected`,
with the terminal's `mt5_retcode`.

### `errors`

```json
{
  "type": "urn:mt5-bridge:problem:validation-error",
  "title": "Invalid request",
  "status": 422,
  "detail": "the request has 2 invalid value(s); see errors",
  "instance": "/v1/orders",
  "code": "ValidationError",
  "retryable": false,
  "mt5_retcode": null,
  "mt5_last_error": null,
  "errors": [
    { "pointer": "#/volume", "detail": "Field required" },
    { "pointer": "#/side", "detail": "Input should be 'BUY' or 'SELL'" }
  ]
}
```

A value in the request body is located by `pointer`, a JSON Pointer
([RFC 6901](https://www.rfc-editor.org/rfc/rfc6901)) in URI-fragment form.
A query, path or header value is located by `in` and `parameter`:
`{ "in": "query", "parameter": "timeframe", "detail": "..." }`. Malformed
JSON has the pointer `#`, the whole body.

## Problem types

The type is a URN, `urn:mt5-bridge:problem:<name>`. The bridge has no public
host name, so a URL would name a host nobody controls; RFC 9457 §3.1.1 allows
a type that cannot be dereferenced. `mt5-bridge` is not a URN namespace
registered with IANA: the string is an identifier private to this API.

| Type | Status | `code` | gRPC status | Retryable | When |
| --- | --- | --- | --- | --- | --- |
| `urn:mt5-bridge:problem:symbol-not-found` | 404 | `NotFound` | `NOT_FOUND` | no | The terminal does not know the symbol. |
| `urn:mt5-bridge:problem:order-not-found` | 404 | `OrderNotFound` | `NOT_FOUND` | no | No journal entry has this `client_order_id`. |
| `urn:mt5-bridge:problem:position-not-found` | 404 | `PositionNotFound` | `NOT_FOUND` | no | The terminal has no open position with this ticket. |
| `urn:mt5-bridge:problem:account-not-found` | 404 | `AccountNotFound` | `NOT_FOUND` | no | The account catalogue has no account with this alias. |
| `urn:mt5-bridge:problem:idempotency-conflict` | 409 | `IdempotencyConflict` | `ALREADY_EXISTS` | no | A `client_order_id` or `operation_id` was reused with a different payload. |
| `urn:mt5-bridge:problem:order-state-conflict` | 409 | `OrderStateConflict` | `FAILED_PRECONDITION` | no | The order's state does not allow an amend, a reconcile or a resolution, or another amend of the same order is still in flight. |
| `urn:mt5-bridge:problem:amend-refused` | 409 | `AmendRefused` | `FAILED_PRECONDITION` | no | A control of a new order refused an amend: the kill switch, an account switch, an UNKNOWN order of the symbol, a limit the new price breaks, an order with no price to move, or a symbol whose point value the terminal has not reported. `detail` says which. The order is unchanged. |
| `urn:mt5-bridge:problem:rearm-refused` | 409 | `RearmRefused` | `FAILED_PRECONDITION` | no | A rearm of the kill switch while an order is UNKNOWN; `detail` lists them. Reconcile them first. The switch is unchanged. |
| `urn:mt5-bridge:problem:position-state-conflict` | 409 | `PositionStateConflict` | `FAILED_PRECONDITION` | no | A close-by names two positions that are not opposite positions of one symbol. |
| `urn:mt5-bridge:problem:trade-request-rejected` | 409 | `TradeRequestRejected` | `FAILED_PRECONDITION` | no | The trade server refused a request that has no order of its own, such as a position's protections. `mt5_retcode` says why. |
| `urn:mt5-bridge:problem:accounts-unavailable` | 409 | `AccountsUnavailable` | `FAILED_PRECONDITION` | no | No account catalogue is configured, the bridge was not bound through it, or an account's secret lacks a field. |
| `urn:mt5-bridge:problem:account-switch-blocked` | 409 | `AccountSwitchBlocked` | `FAILED_PRECONDITION` | no | The current account still has open or unconfirmed orders, or open positions. Nothing was changed. |
| `urn:mt5-bridge:problem:account-switch-refused` | 409 | `AccountSwitchRefused` | `FAILED_PRECONDITION` | no | The new account was refused or failed a check; `detail` says which account the terminal is on now. |
| `urn:mt5-bridge:problem:unsupported-venue-capability` | 409 | `UnsupportedVenueCapability` | `FAILED_PRECONDITION` | no | The symbol advertises no filling mode the bridge supports, or the account cannot do what was asked (a close-by on a netting account). |
| `urn:mt5-bridge:problem:payload-too-large` | 413 | `PayloadTooLarge` | `RESOURCE_EXHAUSTED` | no | The body exceeds `MT5_BRIDGE_MAX_REQUEST_BODY_BYTES`. |
| `urn:mt5-bridge:problem:validation-error` | 422 | `ValidationError` | `INVALID_ARGUMENT` | no | A body, query or path value is invalid. Carries `errors`. |
| `urn:mt5-bridge:problem:internal-error` | 500 | `InternalError` | `INTERNAL` | no | The bridge failed. The body never quotes the cause; it is in the bridge log. |
| `urn:mt5-bridge:problem:worker-unavailable` | 503 | `WorkerUnavailable` | `UNAVAILABLE` | yes, after 1 s | The worker queue is saturated or the worker stopped. The terminal never saw the command. |
| `urn:mt5-bridge:problem:terminal-unavailable` | 503 | `TerminalUnavailable` | `UNAVAILABLE` | yes, after 5 s | The terminal is disconnected or cannot supply a consistent recent M1 page. |
| `urn:mt5-bridge:problem:secret-store-unavailable` | 503 | `SecretStoreUnavailable` | `UNAVAILABLE` | yes, after 5 s | The account catalogue (OpenBao) could not be read. |
| `urn:mt5-bridge:problem:clock-drift-exceeded` | 503 | `ClockDriftExceeded` | `UNAVAILABLE` | yes, after 60 s | A cancel-replace or an amend was refused because the clock drift is over its threshold. Nothing was journaled or changed. |

A status raised by the HTTP layer with nothing to add (an unknown path, a
method the path does not allow) has the type `about:blank`, the status
phrase as `title`, and the `code` `error` (RFC 9457 §4.2.1).

## HTTP semantics

| Status | Header | Rule |
| --- | --- | --- |
| 405 | `Allow` | [RFC 9110](https://www.rfc-editor.org/rfc/rfc9110) §15.5.6. |
| 503 | `Retry-After: <seconds>` | RFC 9110 §10.2.3. The value is the type's, from the table above. |

## gRPC

A failed call ends with the gRPC status of its problem type, from the table
above. The status message is the problem's `detail`, and the trailing
metadata entry `mt5-bridge-problem-bin` holds a serialized `Problem` message
([`mt5_bridge.proto`](../contracts/mt5_bridge/mt5_bridge.proto)):

| `Problem` field | Meaning |
| --- | --- |
| `type`, `title`, `detail`, `code`, `retryable`, `mt5_retcode`, `mt5_last_error` | as in the REST document; the two `mt5_*` fields are absent where REST has `null` |
| `instance` | the method that failed, `/mt5_bridge.v1.Trading/SubmitOrder` |
| `retry_after_seconds` | on a retryable problem, the value REST sends as `Retry-After` |
| `errors` | only on a validation problem: one `{ field, detail }` per invalid value, `field` being the name of the request field |

The REST member `status` has no field: the status of a gRPC call is the
call's own. The same catalogue decides both, so a client can switch on
`type` or `code` whichever transport it uses.

```
status:  UNAVAILABLE
message: terminal is not connected
mt5-bridge-problem-bin:
  type: "urn:mt5-bridge:problem:terminal-unavailable"
  title: "Terminal unavailable"
  detail: "terminal is not connected"
  instance: "/mt5_bridge.v1.MarketData/GetAccount"
  code: "TerminalUnavailable"
  retryable: true
  retry_after_seconds: 5
```

- A rejection by the trade server is not a failed call: `SubmitOrder`
  succeeds with an order whose `state` is `ORDER_STATE_REJECTED`.
- On the `Stream` call an invalid client message ends the call with the
  validation problem, and a failure inside the bridge with the internal
  error. `RESYNC_REQUIRED` is a message of the stream, as on the WebSocket.
- A status the gRPC library raises itself carries no `Problem`: `UNIMPLEMENTED`
  for an unknown method, `RESOURCE_EXHAUSTED` for a request larger than
  `MT5_BRIDGE_MAX_REQUEST_BODY_BYTES`, `CANCELLED` and `DEADLINE_EXCEEDED`
  when the client gives up.

## WebSocket

`/v1/stream` has no error message; it reports a fault by closing
([RFC 6455](https://www.rfc-editor.org/rfc/rfc6455)).

| Fault | What the client sees |
| --- | --- |
| A client message that is not JSON or does not match `ws_messages.schema.json` | Close code `1008` (policy violation), reason `invalid client message`. |
| A failure inside the bridge | Close code `1011` (internal error), sent by the server. |

`RESYNC_REQUIRED` is a control message, not an error: the executions cursor
fell outside the retained window, and the client reloads through REST.
