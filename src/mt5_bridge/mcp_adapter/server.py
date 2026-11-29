"""The MCP server: one tool per contract operation the configured tool set offers."""

import json
from importlib import resources
from typing import Any

import httpx2
from jsonschema import Draft202012Validator
from jsonschema.protocols import Validator
from mcp import types
from mcp.server.caching import CacheHint
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from starlette.applications import Starlette

from mt5_bridge.mcp_adapter.bridge_client import (
    BridgeResponse,
    MissingArgumentError,
    call_operation,
)
from mt5_bridge.mcp_adapter.config import AdapterConfig, ToolSet
from mt5_bridge.mcp_adapter.contract_tools import Access, Operation, load_operations

GUIDE_URI = "mt5-bridge://guide"
JSON_MEDIA_TYPE = "application/json"

# The tool list and the guide change only when the adapter restarts (another
# release or another MT5_BRIDGE_MCP_TOOLS), and they are the same for every
# caller. Hosts on protocol revision 2026-07-28 may reuse them this long.
_STATIC_TTL_MS = 5 * 60 * 1000

_INSTRUCTIONS = (
    "Tools for one MetaTrader 5 terminal and its active broker account, through the "
    "mt5-bridge gateway. Prices, volumes and money are decimal strings; pass them back exactly. "
    "Call get_health first. A failed call returns a problem document; retry only when "
    "its retryable member is true. Read the resource {guide} before trading. {tools}"
)

_TOOL_SET_NOTE: dict[ToolSet, str] = {
    ToolSet.READ: (
        "This adapter offers the reading tools only: it cannot send, change or cancel "
        "an order, and check_order sends nothing to the market."
    ),
    ToolSet.TRADE: (
        "Trading tools act on a real account: confirm with the user before using them. "
        "The operator's tools (rearm_kill_switch, reconcile_order) are not offered."
    ),
    ToolSet.ALL: "Trading tools act on a real account: confirm with the user before using them.",
}

# Repeating the call with the same arguments does nothing more: an id makes
# the order unique, or the call states a value rather than a change.
_IDEMPOTENT = frozenset(
    {"submitOrder", "replaceOrder", "amendPosition", "closePositionBy", "activateAccount"}
)


def _annotations(operation: Operation) -> types.ToolAnnotations:
    read_only = operation.access is Access.READ
    return types.ToolAnnotations(
        read_only_hint=read_only,
        destructive_hint=not read_only,
        idempotent_hint=read_only or operation.operation_id in _IDEMPOTENT,
        open_world_hint=True,
    )


def _tool(operation: Operation) -> types.Tool:
    return types.Tool(
        name=operation.name,
        title=operation.title,
        description=operation.description,
        input_schema=operation.input_schema,
        output_schema=operation.output_schema,
        annotations=_annotations(operation),
    )


def _text(payload: Any) -> list[types.ContentBlock]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return [types.TextContent(text=text)]


def _error(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=_text(message), is_error=True)


def _success(
    operation: Operation, validator: Validator | None, response: BridgeResponse
) -> types.CallToolResult:
    """The bridge's answer as the text of the result and, when the operation has
    a body, as structured content checked against the tool's output schema.

    The text is the bridge's JSON exactly, for hosts that read no structured
    content; a list stays a list there, while the structured content carries it
    under ``result``. A body that does not conform is a tool error here rather
    than a failure in the agent's client, which checks it too.
    """
    body: Any = response.body
    if validator is None:
        return types.CallToolResult(content=_text("ok" if body is None else body))
    structured = operation.structured(body)
    if response.media_type != JSON_MEDIA_TYPE or not validator.is_valid(structured):
        # Only something between the adapter and the bridge answers like this.
        return _error(
            f"the bridge answered {response.status} with a body its contract does not describe; "
            "it may not come from the bridge and the outcome is not known. Read the state "
            "back before acting again; for an order, use get_order."
        )
    return types.CallToolResult(content=_text(body), structured_content=structured)


def build_server(config: AdapterConfig, http: httpx2.AsyncClient) -> Server[Any]:
    """``http`` must have the bridge address as its base URL.

    Only the operations ``config.tools`` offers are tools; a call to any other
    is refused as an unknown tool, without reaching the bridge.
    """
    contract_version, every_operation = load_operations()
    operations = tuple(op for op in every_operation if config.tools.offers(op.access))
    by_name = {operation.name: operation for operation in operations}
    tools = [_tool(operation) for operation in operations]
    validators: dict[str, Validator] = {
        operation.name: Draft202012Validator(operation.output_schema)
        for operation in operations
        if operation.output_schema is not None
    }

    async def list_tools(
        _context: ServerRequestContext[Any], _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools)

    async def call_tool(
        _context: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        operation = by_name.get(params.name)
        if operation is None:
            return _error(f"unknown tool: {params.name}")
        try:
            response = await call_operation(http, operation, params.arguments or {})
        except MissingArgumentError as error:
            return _error(str(error))
        except httpx2.TimeoutException:
            return _error(
                "the bridge did not answer in time; the outcome is not known. For an order, "
                "repeat the same call with the same id."
            )
        except httpx2.HTTPError as error:
            # Only the exception's type: its text is the transport's, not the bridge's.
            return _error(f"cannot reach the bridge at {config.bridge_url}: {type(error).__name__}")
        if not response.ok:
            # The bridge's problem document (RFC 9457) as it came: type, title, status,
            # detail, instance, code, retryable, mt5_retcode, mt5_last_error, errors.
            return types.CallToolResult(content=_text(response.problem()), is_error=True)
        return _success(operation, validators.get(operation.name), response)

    async def list_resources(
        _context: ServerRequestContext[Any], _params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        return types.ListResourcesResult(
            resources=[
                types.Resource(
                    uri=GUIDE_URI,
                    name="guide",
                    title="How to use the MT5 bridge",
                    description="Rules for reading market data and trading through these tools.",
                    mime_type="text/markdown",
                )
            ]
        )

    async def read_resource(
        _context: ServerRequestContext[Any], params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        if params.uri != GUIDE_URI:
            raise ValueError(f"unknown resource: {params.uri}")
        guide = (
            resources.files("mt5_bridge.mcp_adapter")
            .joinpath("guide.md")
            .read_text(encoding="utf-8")
        )
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(uri=GUIDE_URI, mime_type="text/markdown", text=guide)
            ]
        )

    def input_schema(name: str) -> dict[str, Any] | None:
        operation = by_name.get(name)
        return None if operation is None else operation.input_schema

    static = CacheHint(ttl_ms=_STATIC_TTL_MS, scope="public")
    return Server(
        "mt5-bridge",
        version=contract_version,
        title="MT5 bridge",
        description="Market data and orders for one MetaTrader 5 account, through mt5-bridge.",
        instructions=_INSTRUCTIONS.format(guide=GUIDE_URI, tools=_TOOL_SET_NOTE[config.tools]),
        cache_hints={"tools/list": static, "resources/list": static, "resources/read": static},
        get_tool_input_schema=input_schema,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        on_list_resources=list_resources,
        on_read_resource=read_resource,
    )


def build_http_app(config: AdapterConfig, http: httpx2.AsyncClient, *, host: str) -> Starlette:
    """The adapter as a Streamable HTTP application, served at ``/mcp``.

    It keeps no session state, so every call stands alone.
    """
    server = build_server(config, http)
    return server.streamable_http_app(host=host, json_response=True, stateless_http=True)
