"""harness-runner e2e: the unit suite's fixtures, reused as they are — every test gets HOME and HERMES_HOME inside
its tmp_path (`isolated_home`, autouse) and fake `claude`, `codex` and `pi` first on PATH (`fake_bin`), so the
real ~/.hermes, ~/.claude, ~/.codex and ~/.pi are never touched and no real harness runs."""

import importlib.util
from pathlib import Path

_SOURCE = Path(__file__).resolve().parents[2] / "harnessrunner" / "conftest.py"
_spec = importlib.util.spec_from_file_location("hr_e2e_unit_conftest", _SOURCE)
_unit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_unit)

isolated_home, fake_bin = _unit.isolated_home, _unit.fake_bin
