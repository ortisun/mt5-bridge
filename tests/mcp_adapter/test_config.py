"""Adapter settings."""

import pytest

from mt5_bridge.mcp_adapter.config import DEFAULT_URL, AdapterConfig, ConfigError, ToolSet
from mt5_bridge.mcp_adapter.contract_tools import Access


def test_the_default_is_the_local_bridge() -> None:
    config = AdapterConfig.from_env({})

    assert config.bridge_url == DEFAULT_URL
    assert config.ca_file is None
    assert config.timeout_seconds == 30
    assert config.tools is ToolSet.READ


def test_the_address_the_ca_file_and_the_timeout_come_from_the_environment() -> None:
    config = AdapterConfig.from_env(
        {
            "MT5_BRIDGE_MCP_URL": "https://10.0.0.5:8765/",
            "MT5_BRIDGE_MCP_CA_FILE": "/etc/bridge/ca.pem",
            "MT5_BRIDGE_MCP_TIMEOUT_SECONDS": "2.5",
        }
    )

    assert config.bridge_url == "https://10.0.0.5:8765"
    assert config.ca_file == "/etc/bridge/ca.pem"
    assert config.timeout_seconds == 2.5


@pytest.mark.parametrize("value", ["soon", "0", "-1"])
def test_a_timeout_that_is_not_a_positive_number_is_refused(value: str) -> None:
    with pytest.raises(ConfigError, match="MT5_BRIDGE_MCP_TIMEOUT_SECONDS"):
        AdapterConfig.from_env({"MT5_BRIDGE_MCP_TIMEOUT_SECONDS": value})


@pytest.mark.parametrize(
    ("value", "expected"),
    [("read", ToolSet.READ), (" Trade ", ToolSet.TRADE), ("ALL", ToolSet.ALL), ("", ToolSet.READ)],
)
def test_the_tool_set_comes_from_the_environment(value: str, expected: ToolSet) -> None:
    assert AdapterConfig.from_env({"MT5_BRIDGE_MCP_TOOLS": value}).tools is expected


def test_an_unknown_tool_set_is_refused_with_the_choices() -> None:
    with pytest.raises(ConfigError, match="MT5_BRIDGE_MCP_TOOLS must be one of: read, trade, all"):
        AdapterConfig.from_env({"MT5_BRIDGE_MCP_TOOLS": "everything"})


@pytest.mark.parametrize(
    ("tools", "offered"),
    [
        (ToolSet.READ, {Access.READ}),
        (ToolSet.TRADE, {Access.READ, Access.TRADE}),
        (ToolSet.ALL, {Access.READ, Access.TRADE, Access.OPERATOR}),
    ],
)
def test_each_tool_set_adds_to_the_one_before(tools: ToolSet, offered: set[Access]) -> None:
    assert {access for access in Access if tools.offers(access)} == offered
