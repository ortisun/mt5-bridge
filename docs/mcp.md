# MCP adapter

`mt5-bridge-mcp` lets an AI agent use the bridge through the
[Model Context Protocol](https://modelcontextprotocol.io/). It is a client of
the bridge: each tool is one operation of the REST contract, called over
HTTP. It runs wherever the agent runs (macOS, Linux or Windows) and needs no
terminal.

```
agent (Claude, an IDE, any MCP host)
   │  MCP: stdio or Streamable HTTP
mt5-bridge-mcp
   │  REST v1
mt5-bridge  ──  MetaTrader 5 terminal (Windows)
```

The adapter adds no trading logic and removes no control. The limits, the
kill switch and the dead-man switch are enforced by the bridge, as for any
other client.

## Access

The bridge has no client authentication and the adapter adds none: whoever
can run the adapter can read, trade and rearm the kill switch, within the
bridge's limits. Who can reach the bridge is decided by the network (the
bridge's bind address and the guest firewall, see the
[README](../README.md)).

`MT5_BRIDGE_MCP_TOOLS` chooses which tools the agent is offered (see
[Tool sets](#tool-sets)). It narrows what one agent sees. It does not stop
anyone who can reach the bridge from calling the bridge directly.

## What the agent gets

- **Tools.** One per contract operation in the configured tool set, named in
  snake case after its `operationId` (`getBars` is `get_bars`), with a title
  in words (`Get bars`). Arguments are the operation's path, query and body
  fields in one flat object, with the contract's types, enums and
  decimal-string pattern.
- **Structured results.** Each tool whose operation answers with a body
  declares an output schema, the contract's schema of that body, and returns
  the body as structured content that conforms to it. A list (open orders,
  positions, history) is carried under the member `result`, because
  structured content is an object before protocol revision 2026-07-28. The
  text of the result is still the bridge's JSON exactly, a list as a list,
  for hosts that read no structured content. `heartbeat` answers without a
  body and has no output schema.
- **Hints.** Each tool says whether it is read-only, destructive and
  idempotent, so a host can ask the user before a trading call. The reading
  tools, `check_order` included, are read-only; every other tool is
  destructive.
- **A guide.** The resource `mt5-bridge://guide` and the server instructions
  tell the agent the rules: decimals are strings, one `client_order_id` per
  intent, what `UNKNOWN` means, how to read an error, when to stop and ask.

## Tool sets

`MT5_BRIDGE_MCP_TOOLS` chooses the tools the adapter offers. Each set adds to
the one before:

| Value | Tools |
| --- | --- |
| `read` | every GET operation and `check_order`: market data, the account, the journal, the history. Nothing reaches the market. |
| `trade` | adds `submit_order`, `amend_order`, `cancel_order`, `replace_order`, `activate_kill_switch` and `heartbeat` |
| `all` (default) | adds the operator's tools, `rearm_kill_switch` and `reconcile_order` |

A tool outside the set is not listed, and a call to it is answered as an
unknown tool without reaching the bridge. The server instructions tell the
agent which set it has.

The access of every operation is written in `TOOL_ACCESS` in
`src/mt5_bridge/mcp_adapter/contract_tools.py`: a GET is always `read`, and
an operation of any other method that the contract gains without an entry
there fails `make mcp-operations`. The set for a new operation is therefore
chosen by whoever adds it, not by default.

## Errors

A call the bridge refuses is an MCP tool error (`isError` true) whose text is
the bridge's problem document ([errors.md](errors.md)), member for member:
`type`, `title`, `status`, `detail`, `instance`, `code`, `retryable`,
`mt5_retcode`, `mt5_last_error`, and `errors` on a 422. The adapter adds one
member, `retry_after_seconds`, from the `Retry-After` header of a 503.

```json
{
  "type": "urn:mt5-bridge:problem:order-not-found",
  "title": "Unknown order",
  "status": 404,
  "detail": "unknown client_order_id 'agent-1'",
  "instance": "/v1/orders/agent-1",
  "code": "OrderNotFound",
  "retryable": false,
  "mt5_retcode": null,
  "mt5_last_error": null
}
```

An answer that is not a problem document can only come from something between
the adapter and the bridge, such as a proxy. The adapter reports it with the
same members: type `about:blank`, the status, the code `error`, and
`retryable` false.

A success whose body the contract does not describe (not JSON, or not the
expected shape) also comes only from something between the two. It is a
plain-text tool error saying the outcome is not known, because the bridge
may have acted.

When no answer arrives the tool error is plain text: the bridge could not be
reached, or it did not answer within the timeout. The adapter never repeats a
call by itself. After a timeout the outcome of an order is not known; the
agent repeats the call with the same `client_order_id`, which the bridge
answers with the first order.

## Run it for one agent (stdio)

The agent's host starts the adapter as a subprocess. Install the project with
the `mcp` extra, or run it from a checkout:

```bash
uv run --locked --extra mcp mt5-bridge-mcp
```

Settings come from the environment the host gives the process:

| Variable | Default | Meaning |
| --- | --- | --- |
| `MT5_BRIDGE_MCP_URL` | `http://127.0.0.1:8765` | address of the bridge |
| `MT5_BRIDGE_MCP_CA_FILE` | | CA certificate, when the bridge uses TLS with a private CA |
| `MT5_BRIDGE_MCP_TIMEOUT_SECONDS` | `30` | timeout of one call to the bridge |
| `MT5_BRIDGE_MCP_TOOLS` | `all` | the tools offered: `read`, `trade` or `all` ([Tool sets](#tool-sets)) |

A host configuration, in the JSON form most MCP hosts read:

```json
{
  "mcpServers": {
    "mt5-bridge": {
      "command": "uv",
      "args": ["run", "--locked", "--extra", "mcp", "--directory", "/path/to/mt5-bridge", "mt5-bridge-mcp"],
      "env": {
        "MT5_BRIDGE_MCP_URL": "http://192.168.64.5:8765",
        "MT5_BRIDGE_MCP_TOOLS": "read"
      }
    }
  }
}
```

## Run it for several agents (Streamable HTTP)

```bash
uv run --locked --extra mcp mt5-bridge-mcp --transport http --host 127.0.0.1 --port 8766
```

The endpoint is `http://<host>:8766/mcp`. The adapter keeps no session state.
It speaks protocol revision 2026-07-28 and, through the initialize handshake,
the revisions before it. On 2026-07-28 the tool list and the guide carry a
cache hint: any caller may reuse them for five minutes, since they change only
when the adapter restarts.

The adapter serves plain HTTP. On `127.0.0.1` it rejects requests whose
`Host` or `Origin` is not local. Bound to another address it has neither TLS
nor that check, and everyone who reaches the port reaches the bridge through
it: bind it only to an address on a network you control.

## Letting an agent trade

With the default tool set an agent can trade: the order tools send real
orders, held back only by the bridge's limits and its kill switch. To let an
agent look without trading, start its adapter with `MT5_BRIDGE_MCP_TOOLS=read`.
`trade` keeps rearming the kill switch and reconciling an order out of the
agent's reach.

Start on a demo account. An agent cannot keep a heartbeat going between its
turns, so do not rely on the dead-man switch to protect orders an agent
leaves open: once an agent calls `heartbeat`, its open orders are canceled
when the calls stop.

## Traces

When the process has an active OpenTelemetry span, each call to the bridge
carries its W3C `traceparent` header, and the bridge's spans join that trace
([observability.md](observability.md)). The adapter creates no spans and
configures no exporter of its own.

## When the contract changes

The tools are generated from `contracts/mt5_bridge/openapi.yaml` into
`src/mt5_bridge/mcp_adapter/operations.json`, which is committed so the
installed adapter needs neither the contract file nor a YAML parser. After
editing the contract:

```bash
make mcp-operations
```

`tests/mcp_adapter/test_contract_tools.py` fails while the file is stale.
Extra guidance for a tool goes in `AGENT_NOTES`, and the access of an
operation that is not a GET in `TOOL_ACCESS`, both in
`src/mt5_bridge/mcp_adapter/contract_tools.py`. The output schemas come from
the 2xx answers of each operation; the types they use are written once under
`$defs`, and OpenAPI-only keywords such as `discriminator` are dropped. The WebSocket stream has no
MCP counterpart; an agent reads the latest state with the REST tools.

## What has been tried

The tests in `tests/mcp_adapter/` run an MCP client against the adapter and
the real bridge application over the fake terminal, on both transports and
on both eras of the protocol (the 2025-11-25 handshake and 2026-07-28), in
one process. The SDK's client checks every structured result against the
tool's output schema, so those tests also check that the bridge's answers
conform to the schemas the adapter declares.

On 2026-11-28 the `mt5-bridge-mcp` command was started over stdio, on macOS,
by the SDK's own client, with `MT5_BRIDGE_MCP_TOOLS=read` and no bridge
running: it negotiated 2026-07-28, listed the 15 reading tools, reported the
bridge unreachable, and answered `submit_order` as an unknown tool. Not tried: the `mt5-bridge-mcp` command under any MCP host
(Claude Desktop, Claude Code, an IDE), the adapter against a bridge on a
Windows guest, and TLS with a private CA.
