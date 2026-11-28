"""docs/mcp.md lists exactly the tools the adapter offers, each with its set."""

import re
from pathlib import Path

from mt5_bridge.mcp_adapter.config import ToolSet
from mt5_bridge.mcp_adapter.contract_tools import Access, load_operations

DOC = Path(__file__).resolve().parents[2] / "docs" / "mcp.md"
_ROW = re.compile(r"^\| `(?P<tool>[a-z_]+)` \| `(?P<set>[a-z]+)` \|", re.MULTILINE)


def _first_set(access: Access) -> ToolSet:
    """The smallest tool set that offers a tool of this access."""
    return next(tool_set for tool_set in ToolSet if tool_set.offers(access))


def test_the_tools_table_names_every_tool_with_the_set_that_first_offers_it() -> None:
    section = DOC.read_text(encoding="utf-8").split("\n## Tools\n", 1)[1].split("\n## ", 1)[0]
    documented = {match["tool"]: match["set"] for match in _ROW.finditer(section)}

    _version, operations = load_operations()

    assert documented == {o.name: _first_set(o.access).value for o in operations}
