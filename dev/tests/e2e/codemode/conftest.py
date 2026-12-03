"""code-mode e2e: the unit suite's fixtures, reused as they are (tests/codemode/conftest.py) — HOME and
HERMES_HOME inside tmp_path (``isolated_home``, autouse), no network (``no_network``, autouse), the pinned
Monty (``monty``) and fake tools in the real registry (``fake_tools``); the real ~/.hermes is never touched."""

import importlib.util
from pathlib import Path

_SOURCE = Path(__file__).resolve().parents[2] / "codemode" / "conftest.py"
_spec = importlib.util.spec_from_file_location("cm_e2e_unit_conftest", _SOURCE)
_unit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_unit)

no_network, isolated_home, monty_client_state = _unit.no_network, _unit.isolated_home, _unit.monty_client_state
hermes, monty, fake_tools = _unit.hermes, _unit.monty, _unit.fake_tools
