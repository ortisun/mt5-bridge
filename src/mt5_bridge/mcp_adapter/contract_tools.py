"""Derives the MCP tools from the REST contract.

``build_operations`` is a pure function of the parsed OpenAPI document. Its
output is committed as ``operations.json`` beside this module, so the installed
adapter needs neither the contract file nor a YAML parser at run time.
``tools/generate_mcp_operations.py`` rewrites that file and a test fails when
it is stale.
"""

import copy
import json
import re
from dataclasses import dataclass
from enum import StrEnum
from importlib import resources
from typing import Any, cast

_HTTP_METHODS = ("get", "post", "patch", "delete", "put")

_SCHEMA_REF = "#/components/schemas/"

# OpenAPI keywords that are not JSON Schema: a tool's schema stands alone, so a
# discriminator mapping would point at components it does not carry.
_OPENAPI_ONLY_KEYWORDS = frozenset({"discriminator", "xml", "externalDocs"})

# The member that holds a result which is not a JSON object. Structured content
# must be an object before protocol revision 2026-07-28, and the MCP SDK wraps
# such results under the same name.
RESULT_MEMBER = "result"

# The contract cites design rules by number (docs/design-rules.md); an agent has no use for them.
_CITATION_IN_PARENS = re.compile(r"\s*\((?:plan|ADR|rule|audit)\b[^)]*\)")
_CITATION_INLINE = re.compile(r"\s*—\s*plan §\d+")

# Guidance an agent needs and the contract's terse summaries do not carry.
AGENT_NOTES: dict[str, str] = {
    "getHealth": "Call this first: it tells whether the terminal is connected to the broker.",
    "getSymbol": (
        "Read this before building an order: prices must be multiples of tick_size and "
        "volumes multiples of volume_step within volume_min and volume_max."
    ),
    "listOpenOrders": "This is the bridge's own journal; an order sent outside the bridge is not here.",
    "submitOrder": (
        "Sends a real order to the broker account. Choose a fresh, unique client_order_id; "
        "repeating the call with the same id and the same payload returns the first order "
        "and never sends a second one. A state of UNKNOWN means the bridge could not "
        "confirm the outcome: do not resubmit under a new id, read the order with get_order "
        "and tell the operator. price is required for LIMIT, STOP and STOP_LIMIT orders."
    ),
    "checkOrder": "Asks the terminal whether the order would be accepted. Nothing is sent to the market.",
    "amendOrder": "Send only the fields that change.",
    "cancelOrder": "The returned state can be FILLED when the cancellation lost the race.",
    "replaceOrder": (
        "Choose a fresh operation_id; repeating the call with the same operation_id returns "
        "the stored outcome. Read the outcome field: both orders can end open, or neither."
    ),
    "reconcileOrder": "For an operator resolving an order stuck in UNKNOWN.",
    "resolveOrder": (
        "For an operator, once the outcome of an UNKNOWN order is known outside the bridge."
    ),
    "listHistoryOrders": "from_epoch and to_epoch bound the search window.",
    "listHistoryDeals": "from_epoch and to_epoch bound the search window.",
    "activateKillSwitch": (
        "Emergency stop, and it only escalates: HALT_NEW_ORDERS blocks new orders, "
        "CANCEL_ALL also cancels every open order, FLATTEN also closes every position at "
        "market. Only rearm_kill_switch returns it to NORMAL."
    ),
    "rearmKillSwitch": (
        "Orders are accepted again afterwards. An operator's decision: do not call it "
        "unless the user asked for exactly this."
    ),
    "heartbeat": (
        "The first heartbeat arms the dead-man switch: from then on, open orders are "
        "canceled when heartbeats stop for longer than the bridge's timeout. Do not call "
        "it unless you will keep calling it."
    ),
    "releaseHeartbeat": (
        "Ends the dead-man lease, so open orders are no longer canceled when heartbeats "
        "stop. An operator's decision: do not call it unless the user asked for exactly this."
    ),
}


class Access(StrEnum):
    """What a tool can do to the account, from least to most."""

    READ = "read"
    """Reads the terminal or the journal; sends nothing to the market."""
    TRADE = "trade"
    """Sends, changes or cancels orders, or stops trading."""
    OPERATOR = "operator"
    """Holds or undoes a safety control (the dead-man lease, the kill switch),
    settles an order by hand, or moves the bridge to another account: the
    operator's call."""


# The access of every operation that is not a GET; a GET is always READ. An
# operation added to the contract without an entry here fails the generator, so
# its access is a decision, never a default.
TOOL_ACCESS: dict[str, Access] = {
    "checkOrder": Access.READ,
    "submitOrder": Access.TRADE,
    "amendOrder": Access.TRADE,
    "cancelOrder": Access.TRADE,
    "replaceOrder": Access.TRADE,
    "activateKillSwitch": Access.TRADE,
    "amendPosition": Access.TRADE,
    "closePositionBy": Access.TRADE,
    "heartbeat": Access.OPERATOR,
    "rearmKillSwitch": Access.OPERATOR,
    # Ends the protection the dead-man switch gives to the open orders.
    "releaseHeartbeat": Access.OPERATOR,
    "reconcileOrder": Access.OPERATOR,
    "resolveOrder": Access.OPERATOR,
    # Every later order goes to the account it activates: the operator's call.
    "activateAccount": Access.OPERATOR,
}


@dataclass(frozen=True, slots=True)
class Operation:
    """One contract operation, shaped as an MCP tool."""

    name: str
    title: str
    operation_id: str
    method: str
    path: str
    access: Access
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    """The schema of the structured result; ``None`` when the bridge answers
    without a body."""
    wraps_result: bool
    """The bridge's body is not an object and is carried under ``RESULT_MEMBER``."""
    path_params: tuple[str, ...]
    query_params: tuple[str, ...]
    body_params: tuple[str, ...]

    def structured(self, body: Any) -> Any:
        """The structured content for the bridge's body."""
        return {RESULT_MEMBER: body} if self.wraps_result else body


def tool_name(operation_id: str) -> str:
    """``listOpenOrders`` -> ``list_open_orders``."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", operation_id).lower()


def tool_title(operation_id: str) -> str:
    """``listOpenOrders`` -> ``List open orders``: the name a host shows a person."""
    return tool_name(operation_id).replace("_", " ").capitalize()


def _lookup(document: dict[str, Any], ref: str) -> Any:
    """The target of a local reference such as ``#/components/schemas/Order``."""
    target: Any = document
    for part in ref.removeprefix("#/").split("/"):
        target = target[part]
    return target


def _resolve(node: Any, document: dict[str, Any]) -> Any:
    """A deep copy of ``node`` with every local ``$ref`` replaced by its target."""
    if isinstance(node, dict):
        mapping = cast("dict[str, Any]", node)
        ref = mapping.get("$ref")
        if isinstance(ref, str):
            return _resolve(_lookup(document, ref), document)
        return {key: _resolve(value, document) for key, value in mapping.items()}
    if isinstance(node, list):
        return [_resolve(item, document) for item in cast("list[Any]", node)]
    return copy.deepcopy(node)


def _clean(text: str) -> str:
    text = _CITATION_IN_PARENS.sub("", text)
    text = _CITATION_INLINE.sub("", text)
    return " ".join(text.split())


def _json_schema(node: Any) -> Any:
    """A resolved contract schema as plain JSON Schema 2020-12: OpenAPI-only
    keywords dropped and every description cleaned of citations."""
    if isinstance(node, dict):
        mapping = cast("dict[str, Any]", node)
        return {
            key: _clean(value)
            if key == "description" and isinstance(value, str)
            else _json_schema(value)
            for key, value in mapping.items()
            if key not in _OPENAPI_ONLY_KEYWORDS
        }
    if isinstance(node, list):
        return [_json_schema(item) for item in cast("list[Any]", node)]
    return node


def _with_defs(node: Any, document: dict[str, Any], defs: dict[str, Any]) -> Any:
    """``node`` with each schema it references moved to ``defs`` and its
    ``$ref`` pointed there, so a schema used many times is written once."""
    if isinstance(node, dict):
        mapping = cast("dict[str, Any]", node)
        ref = mapping.get("$ref")
        if isinstance(ref, str):
            if not ref.startswith(_SCHEMA_REF):
                raise ValueError(f"unsupported reference in a response schema: {ref}")
            name = ref.removeprefix(_SCHEMA_REF)
            if name not in defs:
                defs[name] = {}  # reserved first, so that a cycle ends here
                defs[name] = _with_defs(_lookup(document, ref), document, defs)
            return {"$ref": f"#/$defs/{name}"}
        return {key: _with_defs(value, document, defs) for key, value in mapping.items()}
    if isinstance(node, list):
        return [_with_defs(item, document, defs) for item in cast("list[Any]", node)]
    return node


def _is_object(schema: dict[str, Any], defs: dict[str, Any]) -> bool:
    """Whether every value ``schema`` accepts is a JSON object."""
    ref = schema.get("$ref")
    if isinstance(ref, str):
        return _is_object(defs[ref.removeprefix("#/$defs/")], defs)
    if "type" in schema:
        return schema["type"] == "object"
    branches: list[dict[str, Any]] = schema.get("oneOf") or schema.get("anyOf") or []
    if branches:
        return all(_is_object(branch, defs) for branch in branches)
    parts: list[dict[str, Any]] = schema.get("allOf", [])
    return any(_is_object(part, defs) for part in parts)


def _output_schema(
    document: dict[str, Any], operation_id: str, raw: dict[str, Any]
) -> tuple[dict[str, Any] | None, bool]:
    """The tool's output schema, from the operation's success answer, and
    whether the body is wrapped under ``RESULT_MEMBER`` to make it an object.

    ``None`` when the bridge answers without a body. Every 2xx answer of one
    operation must carry the same schema (submitOrder answers 201 for a new
    order and 200 for a replay, both an Order).
    """
    responses: dict[str, Any] = raw["responses"]
    bodies: list[Any] = []
    for status, answer in sorted(responses.items()):
        if not str(status).startswith("2"):
            continue
        response: dict[str, Any] = answer
        if "$ref" in response:
            response = _lookup(document, str(response["$ref"]))
        schema = response.get("content", {}).get("application/json", {}).get("schema")
        if schema is not None:
            bodies.append(schema)
    if not bodies:
        return None, False
    if any(body != bodies[0] for body in bodies[1:]):
        raise ValueError(f"{operation_id}: the success answers have different schemas")

    root: Any = bodies[0]
    if "$ref" in root:
        root = _lookup(document, str(root["$ref"]))
    collected: dict[str, Any] = {}
    body: dict[str, Any] = _json_schema(_with_defs(root, document, collected))
    defs = {name: _json_schema(schema) for name, schema in sorted(collected.items())}

    output: dict[str, Any]
    wraps = not _is_object(body, defs)
    if wraps:
        output = {
            "type": "object",
            "properties": {RESULT_MEMBER: body},
            "required": [RESULT_MEMBER],
            "additionalProperties": False,
        }
    else:
        # The root of an output schema states its type (required through 2025-11-25).
        output = {"type": "object", **body}
    if defs:
        output["$defs"] = defs
    return output, wraps


def _access(operation_id: str, method: str) -> Access:
    access = TOOL_ACCESS.get(operation_id)
    if method == "get":
        if access is not None:
            raise ValueError(f"{operation_id}: a GET is always read; drop it from TOOL_ACCESS")
        return Access.READ
    if access is None:
        raise ValueError(f"{operation_id}: add its access to TOOL_ACCESS")
    return access


def _description(operation: dict[str, Any]) -> str:
    parts = [
        _clean(str(operation[key])) for key in ("summary", "description") if operation.get(key)
    ]
    note = AGENT_NOTES.get(str(operation["operationId"]))
    if note:
        parts.append(note)
    return " ".join(parts)


def _build_operation(
    document: dict[str, Any], path: str, method: str, raw: dict[str, Any]
) -> dict[str, Any]:
    operation_id = str(raw["operationId"])

    properties: dict[str, Any] = {}
    required: list[str] = []
    params: dict[str, list[str]] = {"path": [], "query": [], "body": []}

    def add(name: str, schema: dict[str, Any], *, where: str, is_required: bool) -> None:
        if name in properties:
            raise ValueError(f"{operation_id}: argument {name!r} appears twice")
        properties[name] = schema
        params[where].append(name)
        if is_required:
            required.append(name)

    parameters: list[dict[str, Any]] = _resolve(raw.get("parameters", []), document)
    for parameter in parameters:
        where = str(parameter["in"])
        if where not in ("path", "query"):
            raise ValueError(f"{operation_id}: unsupported parameter location {where!r}")
        schema: dict[str, Any] = _json_schema(parameter["schema"])
        if parameter.get("description"):
            schema["description"] = _clean(str(parameter["description"]))
        add(
            str(parameter["name"]),
            schema,
            where=where,
            is_required=bool(parameter.get("required", False)),
        )

    body = raw.get("requestBody")
    if body is not None:
        body_schema: dict[str, Any] = _resolve(
            body["content"]["application/json"]["schema"], document
        )
        if body_schema.get("type") != "object":
            raise ValueError(f"{operation_id}: the request body must be an object")
        body_required: set[str] = set(body_schema.get("required", []))
        body_properties: dict[str, dict[str, Any]] = body_schema.get("properties", {})
        for name, property_schema in body_properties.items():
            add(
                name, _json_schema(property_schema), where="body", is_required=name in body_required
            )

    output_schema, wraps_result = _output_schema(document, operation_id, raw)
    return {
        "name": tool_name(operation_id),
        "title": tool_title(operation_id),
        "operation_id": operation_id,
        "method": method.upper(),
        "path": path,
        "access": _access(operation_id, method).value,
        "description": _description(raw),
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        "output_schema": output_schema,
        "wraps_result": wraps_result,
        "path_params": params["path"],
        "query_params": params["query"],
        "body_params": params["body"],
    }


def build_operations(document: dict[str, Any]) -> dict[str, Any]:
    """The content of ``operations.json`` for one parsed OpenAPI document."""
    paths: dict[str, dict[str, Any]] = document["paths"]
    operations = [
        _build_operation(document, path, method, item[method])
        for path, item in paths.items()
        for method in _HTTP_METHODS
        if method in item
    ]
    known = {str(operation["operation_id"]) for operation in operations}
    for table, entries in (("AGENT_NOTES", AGENT_NOTES), ("TOOL_ACCESS", TOOL_ACCESS)):
        orphans = set(entries) - known
        if orphans:
            raise ValueError(f"{table} names operations the contract lacks: {sorted(orphans)}")
    return {"contract_version": str(document["info"]["version"]), "operations": operations}


def render_operations(document: dict[str, Any]) -> str:
    """``build_operations`` as the exact text of ``operations.json``."""
    return json.dumps(build_operations(document), indent=2, ensure_ascii=False) + "\n"


def packaged_operations_text() -> str:
    return (
        resources.files("mt5_bridge.mcp_adapter")
        .joinpath("operations.json")
        .read_text(encoding="utf-8")
    )


def load_operations() -> tuple[str, tuple[Operation, ...]]:
    """The contract version and the operations packaged with the adapter."""
    data: dict[str, Any] = json.loads(packaged_operations_text())
    items: list[dict[str, Any]] = data["operations"]
    operations = tuple(
        Operation(
            name=item["name"],
            title=item["title"],
            operation_id=item["operation_id"],
            method=item["method"],
            path=item["path"],
            access=Access(item["access"]),
            description=item["description"],
            input_schema=item["input_schema"],
            output_schema=item["output_schema"],
            wraps_result=item["wraps_result"],
            path_params=tuple(item["path_params"]),
            query_params=tuple(item["query_params"]),
            body_params=tuple(item["body_params"]),
        )
        for item in items
    )
    return str(data["contract_version"]), operations
