"""Contract checkers REQ-009, REQ-010, REQ-011, REQ-012, REQ-017 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in kh_contract_checks_*.
"""

import kh_contract_checks_questions as questions
from kh_contract_harness import run_checker


def test_req_009_needs_input_question(tmp_path, monkeypatch):
    run_checker(questions.check_req_009, "REQ-009", tmp_path, monkeypatch)


def test_req_010_quiet_hours_digest(tmp_path, monkeypatch):
    run_checker(questions.check_req_010, "REQ-010", tmp_path, monkeypatch)


def test_req_011_one_reminder(tmp_path, monkeypatch):
    run_checker(questions.check_req_011, "REQ-011", tmp_path, monkeypatch)


def test_req_012_answer_carried_out(tmp_path, monkeypatch):
    run_checker(questions.check_req_012, "REQ-012", tmp_path, monkeypatch)


def test_req_017_single_question_channel(tmp_path, monkeypatch):
    run_checker(questions.check_req_017, "REQ-017", tmp_path, monkeypatch)
