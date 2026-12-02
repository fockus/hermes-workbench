"""Contract checkers REQ-015, REQ-016, REQ-017 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sa_contract_checks_*.
"""

import sa_contract_checks_agents as agents
import sa_contract_checks_runtime as runtime
from sa_contract_harness import run_checker


def test_req_015_depth_role_downgrade(tmp_path, monkeypatch):
    run_checker(agents.check_req_015, "REQ-015", tmp_path, monkeypatch)


def test_req_016_global_limiter(tmp_path, monkeypatch):
    run_checker(runtime.check_req_016, "REQ-016", tmp_path, monkeypatch)


def test_req_017_settings_doctor_setup(tmp_path, monkeypatch):
    run_checker(runtime.check_req_017, "REQ-017", tmp_path, monkeypatch)
