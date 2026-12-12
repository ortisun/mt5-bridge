"""The MCP tools are exactly the contract's operations."""

import json
import re
from typing import Any, cast

import pytest
from jsonschema import Draft202012Validator

from mt5_bridge.mcp_adapter.contract_tools import (
    RESULT_MEMBER,
    TOOL_ACCESS,
    Access,
    Operation,
    build_operations,
    load_operations,
    packaged_operations_text,
    render_operations,
    tool_name,
    tool_title,
)

from testkit.contracts import load_openapi

_METHODS = {"get", "post", "patch", "delete", "put"}


def test_the_packaged_operations_are_generated_from_the_current_contract() -> None:
    # Stale? Run: make mcp-operations
    assert packaged_operations_text() == render_operations(load_openapi())


def test_every_contract_operation_is_a_tool() -> None:
    document = load_openapi()
    expected = {
        (tool_name(operation["operationId"]), method.upper(), path)
        for path, item in document["paths"].items()
        for method, operation in item.items()
        if method in _METHODS
    }

    version, operations = load_operations()

    assert {(o.name, o.method, o.path) for o in operations} == expected
    assert version == document["info"]["version"]


def test_tool_arguments_merge_path_query_and_body_with_references_inlined() -> None:
    _version, operations = load_operations()
    replace = next(o for o in operations if o.name == "replace_order")

    assert replace.path_params == ("client_order_id",)
    assert "new_client_order_id" in replace.body_params
    assert replace.input_schema["properties"]["volume"]["pattern"] == "^-?[0-9]+(\\.[0-9]+)?$"
    assert replace.input_schema["properties"]["side"]["enum"] == ["BUY", "SELL"]
    assert "client_order_id" in replace.input_schema["required"]
    assert all("$ref" not in json.dumps(o.input_schema) for o in operations)


def test_descriptions_drop_the_citations_of_design_rules() -> None:
    _version, operations = load_operations()

    assert all(
        "plan §" not in o.description and "plan rule" not in o.description for o in operations
    )


def test_a_note_for_an_operation_the_contract_lacks_is_refused() -> None:
    document = load_openapi()
    del document["paths"]["/v1/heartbeat"]

    with pytest.raises(ValueError, match="heartbeat"):
        build_operations(document)


def test_an_argument_name_used_twice_is_refused() -> None:
    document = load_openapi()
    document["paths"]["/v1/orders/{client_order_id}"]["patch"]["requestBody"] = {
        "content": {
            "application/json": {
                "schema": {"type": "object", "properties": {"client_order_id": {"type": "string"}}}
            }
        }
    }

    with pytest.raises(ValueError, match="appears twice"):
        build_operations(document)


def _operation(name: str) -> Operation:
    _version, operations = load_operations()
    return next(o for o in operations if o.name == name)


def _refs(node: Any) -> list[str]:
    if isinstance(node, dict):
        mapping = cast("dict[str, Any]", node)
        found = [str(mapping["$ref"])] if "$ref" in mapping else []
        return found + [ref for value in mapping.values() for ref in _refs(value)]
    if isinstance(node, list):
        return [ref for item in cast("list[Any]", node) for ref in _refs(item)]
    return []


class TestOutputSchemas:
    def test_every_output_schema_is_a_valid_json_schema_with_an_object_root(self) -> None:
        _version, operations = load_operations()

        for operation in operations:
            if operation.output_schema is None:
                continue
            Draft202012Validator.check_schema(operation.output_schema)
            assert operation.output_schema["type"] == "object", operation.name

    def test_a_reference_points_inside_the_schema_that_carries_it(self) -> None:
        _version, operations = load_operations()

        for operation in operations:
            schema = operation.output_schema or {}
            defs: dict[str, Any] = schema.get("$defs", {})
            for ref in _refs(schema):
                assert ref.removeprefix("#/$defs/") in defs, (operation.name, ref)

    def test_an_object_body_is_the_structured_result_itself(self) -> None:
        account = _operation("get_account")

        assert account.wraps_result is False
        assert account.output_schema is not None
        assert "balance" in account.output_schema["properties"]
        assert account.structured({"balance": "1.00"}) == {"balance": "1.00"}

    def test_a_list_body_is_carried_under_the_result_member(self) -> None:
        open_orders = _operation("list_open_orders")

        assert open_orders.wraps_result is True
        assert open_orders.output_schema is not None
        assert open_orders.output_schema["required"] == [RESULT_MEMBER]
        assert open_orders.output_schema["properties"][RESULT_MEMBER]["type"] == "array"
        assert open_orders.structured([]) == {RESULT_MEMBER: []}

    def test_a_union_of_objects_states_its_object_type_and_keeps_its_branches(self) -> None:
        replace = _operation("replace_order")

        assert replace.wraps_result is False
        assert replace.output_schema is not None
        assert replace.output_schema["type"] == "object"
        assert len(replace.output_schema["oneOf"]) == 6
        assert "discriminator" not in json.dumps(replace.output_schema)

    def test_an_operation_without_a_body_has_no_output_schema(self) -> None:
        assert _operation("heartbeat").output_schema is None

    def test_output_descriptions_drop_the_citations_of_design_rules(self) -> None:
        text = json.dumps([o.output_schema for o in load_operations()[1]])

        assert re.search(r"plan (§|rule)", text) is None

    def test_success_answers_with_different_schemas_are_refused(self) -> None:
        document = load_openapi()
        responses = document["paths"]["/v1/orders"]["post"]["responses"]
        responses["200"] = {
            "description": "replay",
            "content": {"application/json": {"schema": {"type": "object"}}},
        }

        with pytest.raises(ValueError, match="different schemas"):
            build_operations(document)


class TestAccess:
    def test_reading_tools_are_the_gets_and_check_order(self) -> None:
        _version, operations = load_operations()

        read = {o.name for o in operations if o.access is Access.READ}

        assert read == {o.name for o in operations if o.method == "GET"} | {"check_order"}

    def test_the_operator_tools_hold_the_lease_undo_safety_controls_settle_and_switch(
        self,
    ) -> None:
        """``heartbeat`` too: an agent cannot keep a lease going between its
        turns, so arming one would cancel its own orders."""
        _version, operations = load_operations()

        operator = {o.name for o in operations if o.access is Access.OPERATOR}

        assert operator == {
            "rearm_kill_switch",
            "heartbeat",
            "release_heartbeat",
            "reconcile_order",
            "resolve_order",
            "activate_account",
        }

    def test_an_operation_that_is_not_a_get_needs_an_access(self) -> None:
        document = load_openapi()
        document["paths"]["/v1/orders/{client_order_id}"]["post"] = {
            **document["paths"]["/v1/orders/{client_order_id}/reconcile"]["post"],
            "operationId": "touchOrder",
        }

        with pytest.raises(ValueError, match="touchOrder: add its access"):
            build_operations(document)

    def test_a_get_listed_with_an_access_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(TOOL_ACCESS, "getAccount", Access.TRADE)

        with pytest.raises(ValueError, match="getAccount: a GET is always read"):
            build_operations(load_openapi())

    def test_an_access_for_an_operation_the_contract_lacks_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(TOOL_ACCESS, "launchRocket", Access.TRADE)

        with pytest.raises(ValueError, match="TOOL_ACCESS names operations"):
            build_operations(load_openapi())


def test_a_tool_title_is_its_name_in_words() -> None:
    assert tool_title("listOpenOrders") == "List open orders"
    assert _operation("rearm_kill_switch").title == "Rearm kill switch"
