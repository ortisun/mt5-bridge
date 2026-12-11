"""Adapter settings, read from the environment of the process the agent starts."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from mt5_bridge.mcp_adapter.contract_tools import Access

DEFAULT_URL = "http://127.0.0.1:8765"


class ConfigError(ValueError):
    """A setting is invalid; the message names the variable."""


class ToolSet(StrEnum):
    """Which tools the adapter offers (``MT5_BRIDGE_MCP_TOOLS``)."""

    READ = "read"
    """Market data, the account, the journal and ``check_order``: nothing that
    reaches the market."""
    TRADE = "trade"
    """Adds the order tools and the kill switch."""
    ALL = "all"
    """Adds the operator's tools: the dead-man lease, rearming the kill switch,
    reconciling an order and switching accounts."""

    def offers(self, access: Access) -> bool:
        return access in _OFFERED[self]


_OFFERED: dict[ToolSet, frozenset[Access]] = {
    ToolSet.READ: frozenset({Access.READ}),
    ToolSet.TRADE: frozenset({Access.READ, Access.TRADE}),
    ToolSet.ALL: frozenset(Access),
}


@dataclass(frozen=True, slots=True)
class AdapterConfig:
    bridge_url: str
    ca_file: str | None
    timeout_seconds: float
    tools: ToolSet = ToolSet.ALL

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> AdapterConfig:
        try:
            timeout = float(env.get("MT5_BRIDGE_MCP_TIMEOUT_SECONDS", "30"))
        except ValueError as error:
            raise ConfigError("MT5_BRIDGE_MCP_TIMEOUT_SECONDS must be a number") from error
        if timeout <= 0:
            raise ConfigError("MT5_BRIDGE_MCP_TIMEOUT_SECONDS must be greater than zero")

        tools_value = env.get("MT5_BRIDGE_MCP_TOOLS", "").strip().lower() or ToolSet.READ.value
        try:
            tools = ToolSet(tools_value)
        except ValueError as error:
            choices = ", ".join(tool_set.value for tool_set in ToolSet)
            raise ConfigError(f"MT5_BRIDGE_MCP_TOOLS must be one of: {choices}") from error

        return cls(
            bridge_url=env.get("MT5_BRIDGE_MCP_URL", DEFAULT_URL).rstrip("/"),
            ca_file=env.get("MT5_BRIDGE_MCP_CA_FILE") or None,
            timeout_seconds=timeout,
            tools=tools,
        )
