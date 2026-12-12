# MCP adapter

`mt5-bridge-mcp` lets an AI agent use the bridge through the
[Model Context Protocol](https://modelcontextprotocol.io/). It is a client of
the bridge: each tool is one operation of the REST contract, called over
HTTP. It runs wherever the agent runs (macOS, Linux or Windows) and needs no
terminal.

```
agent (Claude Code, Claude Desktop, an IDE, any MCP host)
   │  MCP: stdio or Streamable HTTP
mt5-bridge-mcp
   │  REST v1
mt5-bridge  ──  MetaTrader 5 terminal (Windows)
```

The adapter adds no trading logic and removes no control. The limits, the
kill switch and the dead-man switch are enforced by the bridge, as for any
other client.

## Quick start

### 1. A bridge the agent's machine can reach

Either the bridge on the Windows guest ([install-utm.md](install-utm.md)),
or one on this machine with the fake terminal's demo data, which is enough to
try the tools without an account:

```bash
MT5_BRIDGE_CLIENT_BACKEND=fake uv run --locked python -m mt5_bridge.main
```

Check it answers from the machine where the agent runs:

```bash
curl http://192.168.64.5:8765/v1/health
```

Use the guest's address, or `127.0.0.1` for a local bridge. On the guest,
the firewall admits the port only from the host address that the install was
given.

### 2. The adapter

A checkout of this repository with [uv](https://docs.astral.sh/uv/) is all
it needs. `uv run --locked --extra mcp` installs the locked dependencies the
first time it runs. The commands below assume the checkout is at
`/path/to/mt5-bridge`.

### 3. Add it to the host

Start with `MT5_BRIDGE_MCP_TOOLS=read`, which offers the reading tools only
([Tool sets](#tool-sets)), and widen it when you mean to let the agent trade.

**Claude Code.** The name comes first, then the variables, then the command
after `--`:

```bash
claude mcp add mt5-bridge \
  -e MT5_BRIDGE_MCP_URL=http://192.168.64.5:8765 \
  -e MT5_BRIDGE_MCP_TOOLS=read \
  -- uv run --locked --extra mcp --directory /path/to/mt5-bridge mt5-bridge-mcp
```

The default scope is `local`: this project only, for you only. `-s user`
makes it available in every project. `-s project` writes it to `.mcp.json`
in the project, which is meant to be committed and shared, so everyone who
opens the project gets an agent that reaches your bridge. `claude mcp get
mt5-bridge` shows whether it connects, and `/mcp` shows the same inside a
session. To change a variable, remove the server
(`claude mcp remove mt5-bridge`) and add it again.

**Claude Desktop.** Add the server to `claude_desktop_config.json`
(`~/Library/Application Support/Claude/` on macOS,
`%APPDATA%\Claude\` on Windows) and restart the app:

```json
{
  "mcpServers": {
    "mt5-bridge": {
      "command": "/absolute/path/to/uv",
      "args": ["run", "--locked", "--extra", "mcp", "--directory", "/path/to/mt5-bridge", "mt5-bridge-mcp"],
      "env": {
        "MT5_BRIDGE_MCP_URL": "http://192.168.64.5:8765",
        "MT5_BRIDGE_MCP_TOOLS": "read"
      }
    }
  }
}
```

A desktop app does not start from your shell and may not find `uv` on its
`PATH`, so give its absolute path (`which uv`).

**Other hosts** (IDEs, other agents) read the same `mcpServers` form or ask
for the same three things: the command `uv`, its arguments, and the
variables.

**Several agents, one adapter.** Run the adapter over Streamable HTTP
([below](#run-it-for-several-agents-streamable-http)) and point each host at
it:

```bash
claude mcp add --transport http mt5-bridge http://127.0.0.1:8766/mcp
```

The tool set is then the adapter's, chosen where it was started.

### 4. Check it

Ask the agent to call `get_health`. It answers with the state of the bridge
and whether the terminal is connected. With the fake terminal,
`list_symbols` returns one demo symbol, `WINZ25`.

## Tools

The tools, with the set that first offers each one
([Tool sets](#tool-sets)). Their arguments and results are those of the
contract operation of the same name in camel case
(`contracts/mt5_bridge/openapi.yaml`); `tests/mcp_adapter/test_docs.py`
fails when this table and the tools differ.

| Tool | Set | What it does |
| --- | --- | --- |
| `get_health` | `read` | state of the bridge, the terminal and the broker connection; call it first |
| `get_terminal` | `read` | terminal build, broker, server, whether algo trading is enabled |
| `get_account` | `read` | balance, equity, margin, currency, position accounting, and which catalogue account is active |
| `get_limits` | `read` | the limits every new order is checked against: allowlist, volume per order, rate, open notional, daily loss, position per root |
| `list_accounts` | `read` | the accounts of the operator's catalogue (OpenBao), never a password |
| `list_symbols` | `read` | the symbols the terminal offers |
| `get_symbol` | `read` | one symbol's rules: tick size, volume step and limits, filling modes, trading phase |
| `get_symbol_margin` | `read` | the margin one order would need, from the terminal's calculator; sends nothing |
| `get_symbol_profit` | `read` | the profit or loss of a trade between two prices, from the terminal's calculator |
| `get_bars` | `read` | closed bars of a symbol in a date range, in pages |
| `get_latest_tick` | `read` | the last tick of a symbol |
| `get_ticks` | `read` | ticks of a symbol in a date range, by cursor |
| `get_book` | `read` | book depth of a symbol |
| `list_open_orders` | `read` | the open orders in the bridge's journal |
| `get_order` | `read` | one order of the journal, by `client_order_id` |
| `list_positions` | `read` | open positions, each with its `ticket` |
| `get_position` | `read` | one open position, by `ticket` |
| `list_history_orders` | `read` | the terminal's order history in a date range |
| `list_history_deals` | `read` | the terminal's deal history in a date range |
| `check_order` | `read` | asks the terminal whether an order would be accepted; sends nothing |
| `submit_order` | `trade` | sends an order, once per `client_order_id` |
| `amend_order` | `trade` | changes the price, protections or expiry of an open order |
| `cancel_order` | `trade` | cancels an open order |
| `replace_order` | `trade` | cancels an order and sends its replacement, once per `operation_id` |
| `activate_kill_switch` | `trade` | stops trading: halt new orders, cancel all, or flatten |
| `heartbeat` | `all` | arms and feeds the dead-man switch |
| `amend_position` | `trade` | sets or removes a position's stop loss and take profit |
| `close_position_by` | `trade` | closes a position against an opposite one (hedging accounts), once per `client_order_id` |
| `rearm_kill_switch` | `all` | returns the kill switch to normal, with a reason; refused while an order is UNKNOWN |
| `release_heartbeat` | `all` | ends the dead-man lease, so silence no longer cancels open orders |
| `resolve_order` | `all` | settles an `UNKNOWN` order by hand once its outcome is known, with a reason |
| `reconcile_order` | `all` | settles an order stuck in `UNKNOWN` from the terminal's history |
| `activate_account` | `all` | logs the terminal in to another account of the operator's catalogue |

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
  The instructions also say which tool set the agent has.

## Tool sets

`MT5_BRIDGE_MCP_TOOLS` chooses the tools the adapter offers. Each set adds to
the one before:

| Value | Tools |
| --- | --- |
| `read` (default) | every GET operation and `check_order`: market data, the account, the journal, the history. Nothing reaches the market. |
| `trade` | adds `submit_order`, `amend_order`, `cancel_order`, `replace_order`, `amend_position`, `close_position_by` and `activate_kill_switch` |
| `all` | adds the operator's tools, `rearm_kill_switch`, `heartbeat`, `release_heartbeat`, `reconcile_order`, `resolve_order` and `activate_account` |

A tool outside the set is not listed, and a call to it is answered as an
unknown tool without reaching the bridge. The server instructions tell the
agent which set it has.

The access of every operation is written in `TOOL_ACCESS` in
`src/mt5_bridge/mcp_adapter/contract_tools.py`: a GET is always `read`, and
an operation of any other method that the contract gains without an entry
there fails `make mcp-operations`. The set for a new operation is therefore
chosen by whoever adds it, not by default.

## Settings

Settings come from the environment the host gives the adapter's process:

| Variable | Default | Meaning |
| --- | --- | --- |
| `MT5_BRIDGE_MCP_URL` | `http://127.0.0.1:8765` | address of the bridge; `https://` when the bridge uses TLS |
| `MT5_BRIDGE_MCP_CA_FILE` | | CA certificate, when the bridge uses TLS with a private CA |
| `MT5_BRIDGE_MCP_TIMEOUT_SECONDS` | `30` | timeout of one call to the bridge |
| `MT5_BRIDGE_MCP_TOOLS` | `read` | the tools offered: `read`, `trade` or `all` ([Tool sets](#tool-sets)) |

An invalid value stops the adapter at start with a message that names the
variable; a host reports it as a server that failed to connect.

The command line chooses the transport:

| Option | Default | Meaning |
| --- | --- | --- |
| `--transport` | `stdio` | `stdio` for one host that starts the adapter, `http` for Streamable HTTP |
| `--host` | `127.0.0.1` | bind address, with `--transport http` |
| `--port` | `8766` | port, with `--transport http` |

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

## Run it for several agents (Streamable HTTP)

```bash
MT5_BRIDGE_MCP_TOOLS=read uv run --locked --extra mcp mt5-bridge-mcp --transport http --host 127.0.0.1 --port 8766
```

The endpoint is `http://<host>:8766/mcp`. The adapter keeps no session state.
It speaks protocol revision 2026-07-28 and, through the initialize handshake,
the revisions before it. On 2026-07-28 the tool list and the guide carry a
cache hint: any caller may reuse them for five minutes, since they change only
when the adapter restarts.

A `GET` on `/mcp` opens a stream that stays open, so a plain `curl` there
never returns; to see whether the adapter is up, add it to a host and check
the connection there.

The adapter serves plain HTTP. On `127.0.0.1` it rejects requests whose
`Host` or `Origin` is not local. Bound to another address it has neither TLS
nor that check, and everyone who reaches the port reaches the bridge through
it: bind it only to an address on a network you control.

## Letting an agent trade

The default tool set is `read`: an agent can look but not trade. To let it
trade, start its adapter with `MT5_BRIDGE_MCP_TOOLS=trade`; the order tools
then send real orders, held back only by the bridge's limits and its kill
switch.
`trade` keeps rearming the kill switch, the dead-man lease and
reconciling an order out of the agent's reach; the operator does those ([runbook.md](runbook.md)).

Start on a demo account. An agent cannot keep a heartbeat going between its
turns, so `heartbeat` is an operator's tool: an agent with `trade` cannot arm
a lease that would cancel its own orders between turns, and the dead-man
switch does not protect the orders it leaves open. A bridge started with
`MT5_BRIDGE_REQUIRE_LEASE=true` refuses every order that adds exposure
without a live lease, so an agent with `trade` can then only reduce.

## When something fails

| What you see | Why, and what to do |
| --- | --- |
| The host says the server failed to start or to connect | Run the same command in a terminal: a wrong `--directory`, a missing `uv`, or an invalid `MT5_BRIDGE_MCP_*` value prints its reason there. In Claude Desktop, give `uv` by its absolute path. |
| Every tool answers `cannot reach the bridge at ...` | The adapter starts, but the bridge is not reachable from this machine: check `MT5_BRIDGE_MCP_URL` with `curl .../v1/health`, the bridge's bind address, and the guest firewall. |
| `did not answer in time; the outcome is not known` | The bridge took longer than `MT5_BRIDGE_MCP_TIMEOUT_SECONDS`. For an order, read it back with `get_order` before anything else. |
| A tool is missing, or `unknown tool: ...` | It is outside `MT5_BRIDGE_MCP_TOOLS`. Change the variable and restart the adapter (in Claude Code, remove the server and add it again). |
| `TerminalUnavailable`, `retryable` true | The terminal is disconnected; the bridge says when to retry in `retry_after_seconds`. See [runbook.md](runbook.md#disconnected-terminal). |
| `Unknown symbol` (404) | The name differs on this broker; `list_symbols` gives the names. |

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

`tests/mcp_adapter/test_contract_tools.py` fails while the file is stale, and
`tests/mcp_adapter/test_docs.py` while the [Tools](#tools) table misses a
tool. Extra guidance for a tool goes in `AGENT_NOTES`, and the access of an
operation that is not a GET in `TOOL_ACCESS`, both in
`src/mt5_bridge/mcp_adapter/contract_tools.py`. The output schemas come from
the 2xx answers of each operation; the types they use are written once under
`$defs`, and OpenAPI-only keywords such as `discriminator` are dropped. The
WebSocket stream has no MCP counterpart; an agent reads the latest state with
the REST tools.

## What has been tried

The tests in `tests/mcp_adapter/` run an MCP client against the adapter and
the real bridge application over the fake terminal, on both transports and
on both eras of the protocol (the 2025-11-25 handshake and 2026-07-28), in
one process. The SDK's client checks every structured result against the
tool's output schema, so those tests also check that the bridge's answers
conform to the schemas the adapter declares.

On 2026-11-28, on macOS, against a local bridge with the fake terminal
(`MT5_BRIDGE_CLIENT_BACKEND=fake`):

- Claude Code 2.1.332 started the adapter over stdio with
  `MT5_BRIDGE_MCP_TOOLS=read`, listed the 15 reading tools, and called
  `get_account` and `get_symbol`; the 404 of an unknown symbol reached the
  agent as the bridge's problem document.
- Claude Code reached the adapter over Streamable HTTP, started with
  `MT5_BRIDGE_MCP_TOOLS=trade`: it listed 21 tools, without
  `rearm_kill_switch` and `reconcile_order`, and called `list_symbols`.
- `claude mcp add`, as written in the [Quick start](#3-add-it-to-the-host),
  added the server, and `claude mcp get` reported it connected.

Not tried: Claude Desktop or any other host, an order sent by an agent
through a host, the adapter against a bridge on the Windows guest, and TLS
with a private CA.
