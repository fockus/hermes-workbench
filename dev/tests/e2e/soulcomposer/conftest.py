"""soul-composer e2e: the unit suite's ``sc_home`` (tests/soulcomposer/conftest.py), reused as it is — HOME and
HERMES_HOME inside tmp_path with ``profiles/coder`` — and a clean stock plugin-manager slate around every test."""

import importlib.util
import sys
from pathlib import Path

import pytest

_SOURCE = Path(__file__).resolve().parents[2] / "soulcomposer" / "conftest.py"
_spec = importlib.util.spec_from_file_location("sc_e2e_unit_conftest", _SOURCE)
_unit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_unit)

sc_home = _unit.sc_home


@pytest.fixture(autouse=True)
def stock_plugins():
    """Every cached manager and bare-name claim dropped before and after the test, and the plugin modules it loaded."""
    import hermes_cli.plugins as host_plugins

    before = {m for m in sys.modules if m.startswith("hermes_plugins.")}
    host_plugins._reset_plugin_managers_for_tests()
    yield
    host_plugins._reset_plugin_managers_for_tests()
    for name in [m for m in sys.modules if m.startswith("hermes_plugins.") and m not in before]:
        del sys.modules[name]
