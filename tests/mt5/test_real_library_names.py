"""Every MetaTrader5 name real_client.py uses exists in the real package.

The scripted module of the other real-client tests answers any upper-case
name, so they cannot see a constant the package lacks (the SYMBOL_EXPIRATION_*
flags were such names). The package installs only on Windows: this test runs
in the Windows job of CI and is skipped elsewhere.
"""

import re
import sys
from pathlib import Path

import pytest

import mt5_bridge

REAL_CLIENT = Path(mt5_bridge.__file__).parent / "mt5" / "real_client.py"
NAME = re.compile(r"\bMetaTrader5\.([A-Za-z_][A-Za-z0-9_]*)")
# Aliases of typings/MetaTrader5 used only in annotations, which Python 3.14
# does not evaluate.
TYPING_ONLY = frozenset({"BarRow"})


def test_every_name_the_real_client_uses_is_in_the_package() -> None:
    if sys.platform != "win32":
        pytest.skip("the MetaTrader5 package installs only on Windows")
    library = pytest.importorskip("MetaTrader5")
    used = set(NAME.findall(REAL_CLIENT.read_text(encoding="utf-8"))) - TYPING_ONLY

    assert used
    assert sorted(name for name in used if not hasattr(library, name)) == []
